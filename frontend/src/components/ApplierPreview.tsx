'use client'

import { buttonClasses } from './ui/Button'
import { useState, useCallback, useEffect, useRef } from 'react'
import { useI18n } from '@/contexts/I18nContext'
import { useAuth } from '@/contexts/AuthContext'
import { onBeforeTimeoutSignOut, stashEditorDraft, takeEditorDraft } from '@/lib/sessionLimit'
import { LOCALES, type Locale } from '@/locales'
import { TOKENS } from '@/lib/tokens'
import { getScoreBand } from '@/lib/scoreBand'
import type { Job } from '@/lib/data'
import type { ApiFeedJob, CopilotResponse, MatchScoreResult, TailorApiResponse, TemplateInfo } from '@/lib/apiTypes'
import type { ParsedCV } from '@/lib/cv'
import { parseCv, toLiveEditorCvData, resetToOriginal } from '@/lib/cvParser'
import { applyCvPatch, jsonEqual } from '@/lib/cvPatch'
import { fetchTemplates, setDefaultTemplate, renderPdf, downloadCvPdf, fetchMatchScore, fetchCachedCV, markJobApplied, ensureFreshToken, getAuthHeaders, saveCv } from '@/lib/api'
import { MatchScorePanel } from './MatchScorePanel'
import { TemplateSelectorBar } from './TemplateSelectorBar'
import { LiveEditor } from './LiveEditor'
import { RenderWait } from './RenderWait'
import { dominantLanguage } from '@/lib/textLanguage'
import { LANGUAGE_LEVELS, languagesComplete, parseLanguageRows, type LanguageRow } from '@/lib/languagesAnswer'
import type { CvData } from './LiveEditor'

// ── Icons ─────────────────────────────────────────────────────────────────────

function Spinner({ size = 20 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none"
      style={{ animation: 'spin 0.8s linear infinite' }}
    >
      <style>{`@keyframes spin { to { transform: rotate(360deg); } }`}</style>
      <circle cx="12" cy="12" r="9" stroke="currentColor" strokeWidth="2.5" strokeOpacity="0.25" />
      <path d="M12 3a9 9 0 0 1 9 9" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" />
    </svg>
  )
}

function CheckIcon({ s = 16 }: { s?: number }) {
  return (
    <svg width={s} height={s} viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="2.25" strokeLinecap="round" strokeLinejoin="round">
      <polyline points="20 6 9 17 4 12" />
    </svg>
  )
}

const asLocale = (v: unknown): Locale => (LOCALES.some(l => l.code === v) ? v as Locale : 'en')

/** A language's name in the interface language: "Hebrew" / "אנגלית". */
function languageName(code: string, uiLocale: string): string {
  try {
    return new Intl.DisplayNames([uiLocale], { type: 'language' }).of(code) ?? code
  } catch {
    return code
  }
}

function XIcon({ s = 16 }: { s?: number }) {
  return (
    <svg width={s} height={s} viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="2.25" strokeLinecap="round" strokeLinejoin="round">
      <line x1="18" y1="6" x2="6" y2="18" />
      <line x1="6" y1="6" x2="18" y2="18" />
    </svg>
  )
}

function RefreshIcon({ s = 15 }: { s?: number }) {
  return (
    <svg width={s} height={s} viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <polyline points="23 4 23 10 17 10" />
      <path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10" />
    </svg>
  )
}

function WandIcon({ s = 15 }: { s?: number }) {
  return (
    <svg width={s} height={s} viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <path d="M15 4V2" /><path d="M15 16v-2" /><path d="M8 9h2" />
      <path d="M20 9h2" /><path d="M17.8 11.8 19 13" /><path d="M15 9h0" />
      <path d="M17.8 6.2 19 5" /><path d="m3 21 9-9" /><path d="M12.2 6.2 11 5" />
    </svg>
  )
}

function InfoIcon({ s = 15 }: { s?: number }) {
  return (
    <svg width={s} height={s} viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
      <circle cx="12" cy="12" r="10" />
      <line x1="12" y1="8" x2="12" y2="12" />
      <line x1="12" y1="16" x2="12.01" y2="16" />
    </svg>
  )
}

// ── Types ─────────────────────────────────────────────────────────────────────

type Phase =
  | 'idle'          // nothing generated yet
  | 'generating'    // TailorAgent running
  | 'missing_data'  // agent needs user input before it can proceed
  | 'preview'       // PDF ready, awaiting decision
  | 'revising'      // Gatekeeper running
  | 'applying'      // submitting application

interface CvState {
  cvData: Record<string, unknown>
  pdfB64: string
}

interface MissingDataRequest {
  id:       string
  question: string
  context?: string
  /** The user may skip it (location: recommended, not required). */
  optional?: boolean
}

// Answer sent for a skipped optional question; the backend records the
// choice so the question is not asked again (backend user_profile.SKIP_ANSWER).
const SKIP_ANSWER = '__skip__'

// ── Helpers ───────────────────────────────────────────────────────────────────

function pdfDataUrl(b64: string) {
  // #toolbar=0&navpanes=0&scrollbar=0 suppresses Chrome/Firefox's native PDF
  // viewer chrome (the dark toolbar with zoom/print/download controls) so
  // the preview reads as an embedded CV, not an obviously-a-PDF-file frame.
  return `data:application/pdf;base64,${b64}#toolbar=0&navpanes=0&scrollbar=0`
}

// ── JobInfoCard ───────────────────────────────────────────────────────────────

function JobInfoCard({ job }: { job: Job }) {
  const A = useI18n().t.applier
  const band = getScoreBand(job.score)
  return (
    <div className="rounded-xl border border-slate-200 bg-white p-4 mb-5"
      style={{ boxShadow: TOKENS.shadow.card }}>
      <div className="flex items-start gap-3">
        <div className="shrink-0 w-10 h-10 rounded-lg flex items-center justify-center text-[17px] font-bold select-none"
          style={{ background: TOKENS.color.primarySoft, color: TOKENS.color.primary }}>
          {job.company.charAt(0).toUpperCase()}
        </div>
        <div className="min-w-0 flex-1">
          <h3 className="text-[14.5px] font-semibold text-slate-900 leading-snug truncate">
            {job.title}
          </h3>
          <p className="text-[12.5px] text-slate-500 mt-0.5 truncate">
            <span className="font-medium text-slate-700">{job.company}</span>
            <span className="mx-1.5 text-slate-300">·</span>
            {job.location}
          </p>
          <div className="mt-2">
            <span className="inline-block text-[11px] font-semibold px-2 py-0.5 rounded-full tabular-nums"
              style={{ background: band.hexBg, color: band.hexFg }}>
              {A.pct_match.replace('{pct}', job.score.toFixed(1))}
            </span>
          </div>
        </div>
      </div>
    </div>
  )
}

// ── LanguagesAnswer — the core_languages question ────────────────────────────
// Every CV lists the candidate's languages and level (founder, 2026-12-03).
// The answer goes to the server as a JSON list; levels are the five the
// profile and the CV use, so nothing is guessed from free text.

function LanguagesAnswer({ value, onChange, disabled }: {
  value: string
  onChange: (value: string) => void
  disabled: boolean
}) {
  const A = useI18n().t.applier
  const rows = parseLanguageRows(value)
  const set = (next: LanguageRow[]) => onChange(JSON.stringify(next))
  const field = 'rounded-lg border border-slate-200 bg-slate-50 text-[12.5px] text-slate-800 placeholder-slate-400 px-3 py-2 focus:outline-none focus:ring-2 focus:ring-teal-200 disabled:opacity-60'
  return (
    <div className="flex flex-col gap-2">
      {rows.map((r, i) => (
        <div key={i} className="flex gap-2 items-center">
          <input
            dir="auto"
            value={r.language}
            maxLength={20}
            onChange={e => set(rows.map((x, j) => j === i ? { ...x, language: e.target.value } : x))}
            placeholder={A.lang_name_placeholder}
            aria-label={A.lang_name_placeholder}
            disabled={disabled}
            className={`${field} flex-1 min-w-0`}
          />
          <select
            value={r.level}
            onChange={e => set(rows.map((x, j) => j === i ? { ...x, level: e.target.value } : x))}
            aria-label={A.lang_level_placeholder}
            disabled={disabled}
            className={`${field} w-[44%] shrink-0`}
          >
            <option value="">{A.lang_level_placeholder}</option>
            {LANGUAGE_LEVELS.map(l => <option key={l} value={l}>{A.lang_levels[l]}</option>)}
          </select>
          {rows.length > 1 && (
            <button
              type="button"
              onClick={() => set(rows.filter((_, j) => j !== i))}
              disabled={disabled}
              aria-label={A.lang_remove}
              title={A.lang_remove}
              className="shrink-0 w-7 h-7 rounded-lg text-slate-400 hover:text-slate-700 hover:bg-slate-100 transition"
            >
              ×
            </button>
          )}
        </div>
      ))}
      {rows.length < 5 && (
        <button
          type="button"
          onClick={() => set([...rows, { language: '', level: '' }])}
          disabled={disabled}
          className="self-start text-[12px] font-medium text-teal-700 hover:text-teal-900 disabled:opacity-60"
        >
          {A.lang_add}
        </button>
      )}
    </div>
  )
}

// ── MissingDataForm — step-by-step wizard ────────────────────────────────────

function MissingDataForm({
  requests,
  answers,
  onChange,
  onSubmit,
  onSkip,
  submitting,
}: {
  requests:   MissingDataRequest[]
  answers:    Record<string, string>
  onChange:   (id: string, value: string) => void
  /** `extra` carries an answer set in the same click (a skipped last question). */
  onSubmit:   (extra?: Record<string, string>) => void
  onSkip:     () => void
  submitting: boolean
}) {
  const A = useI18n().t.applier
  const [idx, setIdx] = useState(0)

  // Guard against stale index if requests array shrinks (shouldn't happen, but safe)
  const safeIdx   = Math.min(idx, requests.length - 1)
  const current   = requests[safeIdx]
  // Core contact questions (core_name/phone/location) come from the server in
  // English; show them in the UI language. Gap questions are written by the
  // LLM and are shown as-is.
  const coreQ = (A.core_questions as Record<string, { q: string; ctx: string }>)[current?.id ?? '']
  const isFirst   = safeIdx === 0
  const isLast    = safeIdx === requests.length - 1
  const total     = requests.length
  const curAnswer = (answers[current?.id ?? ''] || '').trim()
  const isLangQ   = current?.id === 'core_languages'
  const canNext   = isLangQ ? languagesComplete(curAnswer) : curAnswer.length > 0
  const optional  = !!current?.optional || current?.id === 'core_location' || current?.id === 'core_linkedin'
  const skipped   = curAnswer === SKIP_ANSWER
  // Skipping records the choice and moves on (or submits on the last step,
  // passing the skip along since the parent's state has not updated yet).
  const skipThis  = () => {
    onChange(current.id, SKIP_ANSWER)
    if (isLast) onSubmit({ [current.id]: SKIP_ANSWER })
    else setIdx(i => i + 1)
  }

  if (!current) return null

  return (
    <div
      className="rounded-xl border border-slate-200 bg-white mb-4 flex flex-col"
      style={{ boxShadow: TOKENS.shadow.card, minHeight: 0 }}
    >
      {/* ── Header ── */}
      <div
        className="px-4 py-3 flex items-center justify-between border-b border-slate-100 shrink-0 rounded-t-xl"
        style={{ background: 'oklch(0.97 0.03 80)' }}
      >
        <div className="flex items-center gap-2">
          <span style={{ color: 'oklch(0.48 0.12 60)' }}><InfoIcon s={14} /></span>
          <p className="text-[12.5px] font-semibold" style={{ color: 'oklch(0.35 0.10 60)' }}>
            {A.additional_info}
          </p>
        </div>
        {total > 1 && (
          <span className="text-[11px] font-medium text-slate-400 shrink-0 ml-2">
            {safeIdx + 1} / {total}
          </span>
        )}
      </div>

      {/* ── Question body ── */}
      <div className="px-4 pt-4 pb-3 flex flex-col gap-2">
        <label className="text-[12.5px] font-medium text-slate-700 leading-snug">
          {coreQ?.q ?? current.question}
        </label>
        {(coreQ?.ctx ?? current.context) && (
          <p className="text-[11px] text-slate-400 leading-relaxed">{coreQ?.ctx ?? current.context}</p>
        )}
        {optional && (
          <p className="text-[11px] text-teal-700 leading-relaxed">
            {current.id === 'core_linkedin' ? A.optional_hint_linkedin : A.optional_hint}
          </p>
        )}
        {isLangQ ? (
          <LanguagesAnswer
            value={answers[current.id] || ''}
            onChange={v => onChange(current.id, v)}
            disabled={submitting}
          />
        ) : (
        <textarea
          key={current.id}
          value={skipped ? '' : (answers[current.id] || '')}
          onChange={e => onChange(current.id, e.target.value)}
          placeholder={A.answer_placeholder}
          rows={3}
          disabled={submitting}
          className="w-full rounded-lg border border-slate-200 bg-slate-50 text-[12.5px] text-slate-800 placeholder-slate-400 px-3 py-2 focus:outline-none focus:ring-2 focus:ring-teal-200 disabled:opacity-60 transition resize-none"
        />
        )}
      </div>

      {/* ── Progress dots ── */}
      {total > 1 && (
        <div className="flex justify-center gap-1.5 pb-1 shrink-0">
          {requests.map((_, i) => (
            <div
              key={i}
              className="w-1.5 h-1.5 rounded-full transition-colors duration-200"
              style={{ background: i === safeIdx ? TOKENS.color.primary : 'oklch(0.88 0 0)' }}
            />
          ))}
        </div>
      )}

      {/* ── Actions ── */}
      <div className="px-4 pb-4 pt-2 flex gap-2 shrink-0">
        {/* Back — visible from step 2 onwards */}
        {!isFirst && (
          <button
            onClick={() => setIdx(i => i - 1)}
            disabled={submitting}
            className={`${buttonClasses({ variant: 'quiet', size: 'sm' })} shrink-0`}
          >
            {A.step_back}
          </button>
        )}

        {/* Next or Save & Continue */}
        {!isLast ? (
          <button
            onClick={() => setIdx(i => i + 1)}
            disabled={!canNext || submitting}
            className={`${buttonClasses({ variant: 'primary', size: 'sm' })} flex-1`}
            style={{ background: TOKENS.color.primary }}
          >
            {A.step_next}
          </button>
        ) : (
          <button
            onClick={() => onSubmit()}
            disabled={!canNext || submitting}
            className="flex-1 h-9 rounded-full text-[12.5px] font-semibold text-white flex items-center justify-center gap-1.5 transition disabled:opacity-50 active:scale-[0.98]"
            style={{ background: TOKENS.color.primary }}
          >
            {submitting ? <><Spinner size={13} /> {A.generating}</> : A.save_continue}
          </button>
        )}

        {/* Skip this one question — only for optional ones */}
        {optional && (
          <button
            onClick={skipThis}
            disabled={submitting}
            className={`${buttonClasses({ variant: 'quiet', size: 'sm' })} shrink-0`}
          >
            {A.skip_question}
          </button>
        )}

        {/* Skip — only on the first step so it doesn't appear mid-wizard */}
        {isFirst && (
          <button
            onClick={onSkip}
            disabled={submitting}
            className={`${buttonClasses({ variant: 'quiet', size: 'sm' })} shrink-0`}
            title={A.skip_all_title}
          >
            {A.skip_all}
          </button>
        )}
      </div>
    </div>
  )
}

// ── Banners ───────────────────────────────────────────────────────────────────

function GatekeeperBanner({ message }: { message: string }) {
  const C = useI18n().t.common
  return (
    <div className="rounded-xl px-3.5 py-3 mb-4 text-[12px] leading-relaxed"
      style={{ background: 'oklch(0.97 0.03 80)', border: '1px solid oklch(0.90 0.06 80)', color: 'oklch(0.40 0.12 60)' }}>
      <span className="font-semibold">{C.not_applied}</span>{message}
    </div>
  )
}

function ErrorBanner({ message }: { message: string }) {
  return (
    <div className="rounded-xl px-3.5 py-3 mb-4 text-[12px] leading-relaxed"
      style={{ background: 'oklch(0.97 0.02 25)', border: '1px solid oklch(0.91 0.04 25)', color: TOKENS.color.danger }}>
      {message}
    </div>
  )
}

function EmptyPreview() {
  const A = useI18n().t.applier
  const [before, after] = A.empty_body.split('{cta}')
  return (
    <div className="flex flex-col items-center gap-4 text-center px-10">
      <div className="w-16 h-16 rounded-2xl flex items-center justify-center"
        style={{ background: TOKENS.color.primarySoft }}>
        <svg width="28" height="28" viewBox="0 0 24 24" fill="none"
          stroke={TOKENS.color.primary} strokeWidth="1.5"
          strokeLinecap="round" strokeLinejoin="round">
          <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
          <polyline points="14 2 14 8 20 8" />
          <line x1="16" y1="13" x2="8" y2="13" />
          <line x1="16" y1="17" x2="8" y2="17" />
          <polyline points="10 9 9 9 8 9" />
        </svg>
      </div>
      <div>
        <p className="text-[14px] font-semibold text-slate-700">{A.empty_title}</p>
        <p className="text-[12.5px] text-slate-400 mt-1 leading-relaxed">
          {before}<strong className="text-slate-600">{A.generate_cv}</strong>{after}
        </p>
      </div>
    </div>
  )
}

// ── ApplierPreview ────────────────────────────────────────────────────────────

// Progressive loading status messages. Module scope, not component scope: as a
// component-local literal this array was a fresh reference every render, so the
// rotation effect below could not list it as a dependency without restarting
// its interval on each render. Hoisting makes it a stable constant, which is
// what it always was semantically.

export interface ApplierPreviewProps {
  job:        Job
  /** Full API object — used for the readiness guard before calling the tailor endpoint. */
  feedJob:    ApiFeedJob
  onClose:    () => void
  onApplied?: (jobId: string) => void
}

export function ApplierPreview({ job, feedJob, onClose, onApplied }: ApplierPreviewProps) {
  const C = useI18n().t.common
  const A = useI18n().t.applier
  const { locale } = useI18n()
  const userId = useAuth().user?.id

  /**
   * Language the CV itself is written in, chosen per generation.
   *
   * Seeded from the interface language because that is the best available
   * guess, but deliberately not bound to it: the language someone reads the
   * app in and the language an employer reads their CV in are different
   * decisions, and an Israeli applying to a US company needs to make them
   * differently. Kept in local state rather than saved as a profile setting
   * so the choice is reconsidered per job instead of being decided once and
   * silently applied forever.
   */
  const [cvLang, setCvLang] = useState<Locale>(locale)
  // Follow the interface language until the user overrides it for this job.
  const cvLangTouched = useRef(false)
  useEffect(() => { if (!cvLangTouched.current) setCvLang(locale) }, [locale])
  // The language of the CV on screen (null until one is loaded). When the
  // picker differs from it, the preview offers that language as a new
  // version — picking it used to do nothing until the user also found the
  // small "regenerate" link, so an English CV could not become a Hebrew one.
  const [shownLang, setShownLang] = useState<Locale | null>(null)
  // Languages this job already has a saved CV in: picking one of them loads
  // it (no generation); only a language without one offers "Create".
  const [availableLangs, setAvailableLangs] = useState<string[]>([])
  // Hebrew titles are gendered (מנהל / מנהלת) and a name says nothing
  // reliable about it, so the user picks. Saved to the profile server-side.
  const jdLang = dominantLanguage(feedJob?.jd_text)
  const [switchingLang, setSwitchingLang] = useState(false)

  /**
   * Output-language picker, rendered wherever a generation can be started.
   *
   * It appears in the idle phase (before the first generation) and again in
   * the preview phase beside "regenerate". Leaving it out of preview was a
   * real gap: a cached CV loads straight into preview, so the control was
   * gone while the button that acts on it was still there — the language
   * would come from state the user could no longer see, which is the silent
   * choice this whole feature exists to avoid.
   */
  const cvLanguagePicker = (label: string, hint?: string) => (
    <div>
      <p className="text-[11.5px] font-medium text-slate-500 mb-1.5">{label}</p>
      <div className="grid grid-cols-2 gap-2" role="group" aria-label={label}>
        {LOCALES.map(({ code, native }) => {
          const active = cvLang === code
          return (
            <button
              key={code}
              type="button"
              lang={code}
              aria-pressed={active}
              onClick={() => { cvLangTouched.current = true; setCvLang(code) }}
              className={[
                'h-9 rounded-lg text-[13px] font-semibold border transition-colors',
                active
                  ? 'text-white border-transparent'
                  : 'bg-white text-slate-500 border-slate-200 hover:text-slate-700',
              ].join(' ')}
              style={active ? { background: TOKENS.color.primary } : undefined}
            >
              {native}
            </button>
          )
        })}
      </div>
      {jdLang && cvLang !== jdLang && (
        // Recruiters screen in the posting's language: an English posting
        // searched for English keywords. A nudge, never a block.
        <p className="text-[11px] text-amber-700 mt-1.5">
          {(jdLang === 'en' ? A.cv_lang_hint_en : A.cv_lang_hint_he)}
        </p>
      )}
      {hint && <p className="text-[10.5px] text-slate-400 mt-1.5">{hint}</p>}
    </div>
  )
  const [phase,            setPhase]            = useState<Phase>('idle')
  const [cvState,          setCvState]          = useState<CvState | null>(null)
  const [gkMessage,        setGkMessage]        = useState('')
  const [error,            setError]            = useState('')
  // Missing-data state
  const [missingReqs,      setMissingReqs]      = useState<MissingDataRequest[]>([])
  const [answers,          setAnswers]          = useState<Record<string, string>>({})
  // B2C feature state
  const [matchScore,       setMatchScore]       = useState<MatchScoreResult | null>(null)
  const [selectedTemplate, setSelectedTemplate] = useState('midnight')
  // Every new CV opens in the user's default design (the server renders it
  // there too); the user changes the default from the picker.
  const [defaultTemplateId, setDefaultTemplateId] = useState('midnight')
  const handleSetDefaultTemplate = useCallback((id: string) => {
    const previous = defaultTemplateId
    setDefaultTemplateId(id)
    setDefaultTemplate(id).catch(() => setDefaultTemplateId(previous))
  }, [defaultTemplateId])
  const [templates,        setTemplates]        = useState<TemplateInfo[]>([])
  const [isEditMode,       setIsEditMode]       = useState(false)
  // LiveEditor's edit state — ID-stable ParsedCV (lib/cv.ts), not raw CvData.
  // toLiveEditorCvData() converts to the wire shape only where an API call
  // needs it (fetchMatchScore/renderPdf/saveCv); parseCv() converts back
  // whenever fresh cv_data JSON arrives from the backend.
  const [parsedCv,         setParsedCv]         = useState<ParsedCV | null>(null)
  const [isDirty,          setIsDirty]          = useState(false)
  const [isSaving,         setIsSaving]         = useState(false)
  // Both catch-blocks below used to fail completely silently — spinner
  // stops, nothing tells the user their edit wasn't persisted, and
  // handleEditorSave's failure is reachable from LiveEditor's own 30s
  // autosave timer, not just a manual click. These surface it the same way
  // downloadError already does for PDF download, just above.
  const [saveError,        setSaveError]        = useState<string | null>(null)
  const [isScoreLoading,   setIsScoreLoading]   = useState(false)
  // Draft mode — Copilot/LiveEditor edits only ever touch local state above.
  // hasUnsavedDraft tracks whether that local state has diverged from what's
  // actually persisted server-side; only handleSaveDraft() closes the gap.
  const [hasUnsavedDraft,  setHasUnsavedDraft]  = useState(false)
  const [isSavingDraft,    setIsSavingDraft]    = useState(false)
  const [saveDraftError,   setSaveDraftError]   = useState<string | null>(null)
  // Copilot state
  const [copilotPrompt,    setCopilotPrompt]    = useState('')
  // Ref mirrors copilotPrompt so handleCopilotSubmit always reads the latest
  // typed value even if the callback's closure captured a stale render cycle.
  const copilotPromptRef = useRef('')
  const [isCopilotBusy,    setIsCopilotBusy]    = useState(false)
  const [copilotError,     setCopilotError]     = useState('')
  const [copilotFeedback,  setCopilotFeedback]  = useState<{ status: 'warning' | 'rejected'; message: string } | null>(null)
  const [editHistory,      setEditHistory]      = useState<Array<{ cvData: Record<string, unknown>; pdfB64: string; matchScore: MatchScoreResult | null; chatHistory: { role: string; content: string }[] }>>([])
  const [chatHistory,      setChatHistory]      = useState<{ role: string; content: string }[]>([])


  const isLoading = phase === 'generating' || phase === 'revising' || phase === 'applying'

  const [loadingStatusIdx, setLoadingStatusIdx] = useState(0)
  useEffect(() => {
    if (!isLoading) { setLoadingStatusIdx(0); return }
    const id = setInterval(() => setLoadingStatusIdx(i => (i + 1) % A.loading_statuses.length), 1500)
    return () => clearInterval(id)
  }, [isLoading, A.loading_statuses.length])

  // ── Fetch templates on mount ──────────────────────────────────────────────
  useEffect(() => {
    fetchTemplates().then(({ templates, defaultTemplate }) => {
      setTemplates(templates)
      setDefaultTemplateId(defaultTemplate)
    }).catch(() => {})
  }, [])

  // A saved CV (on open, or when switching to a language that has one).
  const showSavedCv = useCallback((data: Awaited<ReturnType<typeof fetchCachedCV>>) => {
    if (!data || !data.cv_data) return
    setCvState({ cvData: data.cv_data, pdfB64: data.pdf_b64 ?? '' })
    setParsedCv(parseCv(data.cv_data).data)
    setIsDirty(false)
    setIsEditMode(false)
    setShownLang(asLocale(data.cv_locale))
    setAvailableLangs(data.available_locales ?? [])
    if (data.match_score)        setMatchScore(data.match_score)
    if (data.preferred_template) setSelectedTemplate(data.preferred_template)
    setPhase('preview')
  }, [])

  // Picking a language that already has a saved version shows it right away.
  useEffect(() => {
    if (phase !== 'preview' || !shownLang || cvLang === shownLang || !availableLangs.includes(cvLang)) return
    let alive = true
    setSwitchingLang(true)
    fetchCachedCV(job.id, cvLang)
      .then(data => { if (alive && data?.cv_data) showSavedCv(data) })
      .catch(err => console.error('[ApplierPreview] saved CV in other language failed to load:', err))
      .finally(() => { if (alive) setSwitchingLang(false) })
    return () => { alive = false }
  }, [cvLang, shownLang, availableLangs, phase, job.id, showSavedCv])

  // ── Unsaved edits survive the 2-hour sign-out (lib/sessionLimit.ts) ──────
  // Just before a timeout sign-out, hand over text the user has not saved:
  // edits still open in the Live Editor, or edits applied to the preview but
  // not yet saved to the profile. A ref, so the handler always sees the
  // latest state without re-registering on every keystroke.
  const unsavedRef = useRef<() => Record<string, unknown> | null>(() => null)
  unsavedRef.current = () => {
    if (isDirty && parsedCv) return toLiveEditorCvData(parsedCv) as Record<string, unknown>
    if (hasUnsavedDraft && cvState) return cvState.cvData
    return null
  }
  const langRef = useRef<string>(cvLang)
  langRef.current = shownLang ?? cvLang
  useEffect(() => {
    if (!userId) return
    return onBeforeTimeoutSignOut(() => {
      const cvData = unsavedRef.current()
      if (cvData) stashEditorDraft({ userId, jobId: job.id, locale: langRef.current, cvData, savedAt: Date.now() })
    })
  }, [userId, job.id])

  const [restoredDraft, setRestoredDraft] = useState(false)
  const restoreDraft = useCallback(() => {
    if (!userId) return
    const draft = takeEditorDraft(userId, job.id)
    if (!draft) return
    setCvState(prev => ({ cvData: draft.cvData, pdfB64: prev?.pdfB64 ?? '' }))
    setParsedCv(parseCv(draft.cvData).data)
    setShownLang(asLocale(draft.locale))
    setIsDirty(true)          // Save re-renders the PDF and re-scores
    setHasUnsavedDraft(true)  // ...and the banner offers saving to the profile
    setIsEditMode(true)
    setRestoredDraft(true)
    setPhase('preview')
  }, [userId, job.id])

  // ── Auto-load cached CV on mount ──────────────────────────────────────────
  useEffect(() => {
    fetchCachedCV(job.id).then(data => {
      if (!data || !data.cv_data) return
      showSavedCv(data)
      if (!cvLangTouched.current) setCvLang(asLocale(data.cv_locale))
    }).catch(err => {
      // Never swallow this. A cached CV that fails to load leaves the user on
      // the "no CV generated yet" empty state with no indication anything went
      // wrong — so the obvious next move is to regenerate, which costs one of
      // a small number of daily generations to rebuild a CV that already
      // exists. Failing quietly here is what makes that bill invisible.
      console.error('[ApplierPreview] cached CV failed to load:', err)
    }).finally(restoreDraft)   // after the saved CV, so the draft is what shows
  }, [job.id, showSavedCv, restoreDraft])

  // ── Core fetch helper ─────────────────────────────────────────────────────
  const callTailor = useCallback(async (
    supplementalAnswers?: Record<string, string>,
    force = false,
  ) => {
    setPhase('generating')
    setError('')
    setGkMessage('')

    try {
      // Start the run and poll, rather than holding one long request open.
      //
      // Generation takes 60-90s. A request open that long does not survive the
      // path between browser and backend: on Vercel the /api/* rewrite is
      // handled by the platform gateway, which applies its own timeout.
      // next.config.mjs's `experimental.proxyTimeout` raises the limit for
      // Next's own Node proxy only, so it applies in local dev and is ignored
      // in production — which is why this worked on every machine and failed
      // the first time a real user pressed the button. The backend had
      // produced a valid CV; the response had nowhere to go, and this code
      // reported "Unknown error" because the body it tried to parse was an
      // infrastructure error page rather than JSON.
      //
      // Now no single request is long enough for anything in between to have
      // an opinion about it.
      await ensureFreshToken()
      const startRes = await fetch('/api/resumes/tailor/start', {
        method:  'POST',
        headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
        body:    JSON.stringify({
          job_id:               job.id,
          supplemental_answers: supplementalAnswers ?? null,
          cv_locale:            cvLang,
          force,
        }),
      })
      if (!startRes.ok) {
        const err = await startRes.json().catch(() => ({ detail: `HTTP ${startRes.status}` }))
        throw new Error(err.detail ?? `HTTP ${startRes.status}`)
      }
      const { task_id: taskId } = await startRes.json()

      // Poll to a wall-clock deadline rather than a fixed attempt count, so
      // the limit stays meaningful if the interval ever changes.
      const POLL_MS  = 3_000
      // Generous because the work genuinely varies: one production run took
      // 79.5s, another 190s when the provider timed out twice and the client
      // retried. The deadline exists to stop an abandoned task polling
      // forever, not to express how long generation "should" take.
      const DEADLINE = Date.now() + 420_000

      // The CV is persisted independently of the task map, so before
      // reporting any failure it is worth asking whether the work actually
      // succeeded. Reporting an error over a finished CV is the worse mistake
      // — it is what the original bug did.
      const cachedOrThrow = async (): Promise<TailorApiResponse> => {
        const cached = await fetchCachedCV(job.id, cvLang)
        if (cached?.cv_data) return cached as unknown as TailorApiResponse
        throw new Error(A.errors.timeout)
      }

      const pollUntilDone = async (): Promise<TailorApiResponse> => {
        // A 190s generation is ~60 polls. Treating any one failed poll as
        // fatal means a single gateway hiccup discards a CV the backend
        // already produced — which is exactly what happened on the first
        // production run of this code: the work succeeded, one poll came back
        // 502, and the UI reported HTTP 502. Transient failures are retried
        // until the deadline; only a definitive answer ends the loop.
        for (;;) {
          if (Date.now() > DEADLINE) return cachedOrThrow()
          await new Promise(r => setTimeout(r, POLL_MS))

          let poll: { status?: string; result?: unknown; detail?: string; status_code?: number }
          try {
            await ensureFreshToken()
            const pollRes = await fetch(`/api/resumes/tailor/status/${taskId}`, {
              headers: getAuthHeaders(),
              cache:   'no-store',
            })
            // Gone for good: expired, or lost to a restart. Retrying cannot
            // help, so settle it against the cache now.
            if (pollRes.status === 404) return cachedOrThrow()
            // Anything else non-OK is treated as transient. A 502 from the
            // gateway says nothing about whether generation is still running.
            if (!pollRes.ok) continue
            poll = await pollRes.json()
          } catch {
            // Network blip, token refresh failure, unparseable body — all
            // reasons to poll again rather than discard the run.
            continue
          }

          if (poll.status === 'error') throw new Error(poll.detail ?? `HTTP ${poll.status_code}`)
          if (poll.status === 'done')  return poll.result as TailorApiResponse
        }
      }

      const data = await pollUntilDone()

      if (data.status === 'missing_data') {
        setMissingReqs(data.missing_data_requests ?? [])
        setAnswers({})
        setPhase('missing_data')
        return
      }

      // status === "ok"
      setCvState({ cvData: data.cv_data, pdfB64: data.pdf_b64 })
      setShownLang(asLocale(data.cv_locale ?? cvLang))
      setAvailableLangs(data.available_locales ?? [])
      setParsedCv(parseCv(data.cv_data).data)
      setIsDirty(false)
      setIsEditMode(false)
      setHasUnsavedDraft(false)   // /tailor persists its own output — this IS the saved baseline
      if (data.match_score)        setMatchScore(data.match_score)
      if (data.preferred_template) setSelectedTemplate(data.preferred_template)
      setMissingReqs([])
      setPhase('preview')
    } catch (e: unknown) {
      // An aborted fetch surfaces as DOMException('signal is aborted without
      // reason') — a raw internal string that meant nothing to the user and
      // gave no hint that retrying would help. Translate it before it can
      // reach the UI; every other error keeps its (server-authored, already
      // user-facing) detail message.
      const isAbort =
        (e instanceof DOMException && e.name === 'AbortError') ||
        (e instanceof Error && e.name === 'AbortError')

      setError(
        isAbort
          ? A.errors.timeout
          : e instanceof Error
            ? e.message
            : 'CV generation failed. Please try again.',
      )
      setPhase('idle')
    }
  }, [job.id, A.errors.timeout, cvLang])

  // ── Handlers ─────────────────────────────────────────────────────────────

  /**
   * Readiness guard — verifies the job object is fully processed before
   * firing the tailor endpoint.  Under the Zero-Click architecture this
   * should always pass; the guard is a defensive safety net for:
   *   • Race conditions where the modal opens before a status update propagates.
   *   • Stale props from a cached render that predates the pipeline completing.
   *
   * Uses feedJob (ApiFeedJob) because the lightweight Job type has no status
   * or jd_structured fields.
   */
  const handleGenerate = useCallback(() => {
    // A job is ready when the full pipeline has completed:
    //   • status === 'new'  — normal feed path (set by job_store._from_row)
    //   • score_is_proxy === false — set by the /analyze endpoint on the returned
    //     JobMatch before it has been read back from the DB; this is the reliable
    //     signal for jobs opened immediately after manual analysis.
    const pipelineDone =
      (feedJob.status === 'new' || feedJob.score_is_proxy === false) &&
      !!feedJob.jd_structured?.trim()

    console.info('[ApplierPreview] handleGenerate', {
      job_id:          feedJob.job_id,
      status:          feedJob.status,
      score_is_proxy:  feedJob.score_is_proxy,
      has_jd:          Boolean(feedJob.jd_structured),
      pipelineDone,
    })

    if (!pipelineDone) {
      setError(A.errors.still_loading)
      return
    }
    callTailor()
  }, [callTailor, feedJob, A.errors.still_loading])

  const handleSubmitInfo  = useCallback(
    (extra?: Record<string, string>) => callTailor({ ...answers, ...extra }), [callTailor, answers])
  const handleSkipInfo    = useCallback(() => callTailor({}),              [callTailor])

  const handleAnswerChange = useCallback((id: string, value: string) => {
    setAnswers(prev => ({ ...prev, [id]: value }))
  }, [])

  // ── B2C handlers ──────────────────────────────────────────────────────────

  const handleCvDataChange = useCallback((updated: ParsedCV) => {
    setParsedCv(updated)
    setIsDirty(true)
  }, [])

  const handleEditorReset = useCallback(() => {
    setParsedCv(prev => prev ? resetToOriginal(prev) : prev)
    setIsDirty(false)
  }, [])

  const handleEditorSave = useCallback(async () => {
    if (!parsedCv || isSaving) return
    setIsSaving(true)
    setIsScoreLoading(true)
    setSaveError(null)
    try {
      const editedCvData = toLiveEditorCvData(parsedCv)
      const [score, pdfB64] = await Promise.all([
        fetchMatchScore(job.id, editedCvData as Record<string, unknown>, false),
        renderPdf(editedCvData as Record<string, unknown>, selectedTemplate),
      ])
      setMatchScore(score)
      setCvState({ cvData: editedCvData as Record<string, unknown>, pdfB64 })
      // Saving commits the current edits as the new AI-original baseline —
      // re-parse so every field's originalValue/isAiGenerated resets to match.
      setParsedCv(parseCv(editedCvData).data)
      setIsDirty(false)
      setHasUnsavedDraft(true)   // local-only edit — not persisted until handleSaveDraft
      setIsEditMode(false)   // return to PDF view so updated score is front-and-center
    } catch (e: unknown) {
      // Stay in edit mode with isDirty still true — the edit itself is safe
      // (parsedCv is untouched), only the save attempt failed. Reachable
      // from LiveEditor's own 30s autosave timer, not just a manual click,
      // so this can appear without the user having just pressed anything.
      setSaveError(e instanceof Error ? e.message : A.errors.save_failed)
    } finally {
      setIsSaving(false)
      setIsScoreLoading(false)
    }
  }, [parsedCv, isSaving, job.id, selectedTemplate, A.errors.save_failed])

  const handleSaveDraft = useCallback(async () => {
    if (!cvState || isSavingDraft) return
    setIsSavingDraft(true)
    setSaveDraftError(null)
    try {
      await saveCv(job.id, cvState.cvData, matchScore as unknown as Record<string, unknown> | null, shownLang ?? cvLang)
      setHasUnsavedDraft(false)
    } catch (e: unknown) {
      // hasUnsavedDraft stays true — the banner (and this message) remain
      // visible until a retry succeeds, instead of silently disappearing.
      setSaveDraftError(e instanceof Error ? e.message : A.errors.save_draft_failed)
    } finally {
      setIsSavingDraft(false)
    }
  }, [cvState, isSavingDraft, job.id, matchScore, shownLang, cvLang, A.errors.save_draft_failed])

  // ── PDF download ─────────────────────────────────────────────────────────
  // Streams the binary from the server and saves it directly. The embedded
  // preview deliberately hides the browser's own PDF toolbar (see pdfDataUrl),
  // which also hides its download button — so without this control there is no
  // way for a user to actually get their CV out of the app.
  const [isDownloading, setIsDownloading] = useState(false)
  const [downloadError, setDownloadError] = useState<string | null>(null)

  const handleDownloadPdf = useCallback(async () => {
    if (!cvState) return
    setIsDownloading(true)
    setDownloadError(null)
    try {
      await downloadCvPdf(cvState.cvData, selectedTemplate)
    } catch (err) {
      setDownloadError(err instanceof Error ? err.message : A.errors.download_failed)
    } finally {
      setIsDownloading(false)
    }
  }, [cvState, selectedTemplate, A.errors.download_failed])

  // Switching designs re-renders the PDF on the server (a few seconds). It
  // used to happen silently: the old preview stayed up and testers clicked
  // again. Now the chosen tile spins and the preview says it is updating;
  // a slower earlier render can never overwrite a later choice.
  const [renderingTemplate, setRenderingTemplate] = useState<string | null>(null)
  const templateReqRef = useRef(0)
  const handleSelectTemplate = useCallback(async (templateId: string) => {
    setSelectedTemplate(templateId)
    const data = parsedCv ? toLiveEditorCvData(parsedCv) : (cvState?.cvData as CvData | undefined)
    if (!data) return
    const req = ++templateReqRef.current
    setRenderingTemplate(templateId)
    try {
      const pdfB64 = await renderPdf(data as Record<string, unknown>, templateId)
      if (req === templateReqRef.current) setCvState(prev => prev ? { ...prev, pdfB64 } : null)
    } catch { /* leave existing preview intact */ } finally {
      if (req === templateReqRef.current) setRenderingTemplate(null)
    }
  }, [parsedCv, cvState])

  const handleCopilotSubmit = useCallback(async () => {
    // Always read from the ref — guaranteed to hold the latest keystroke value
    // even if the closure was created before the last React render cycle.
    const promptToSend = copilotPromptRef.current.trim()
    if (!promptToSend || !cvState || isCopilotBusy) return
    setIsCopilotBusy(true)
    setCopilotError('')
    setCopilotFeedback(null)
    try {
      await ensureFreshToken()
      const res = await fetch('/api/resumes/copilot', {
        method:  'POST',
        headers: { 'Content-Type': 'application/json', ...getAuthHeaders() },
        body:    JSON.stringify({
          job_id:       job.id,
          cv_data:      cvState.cvData,
          user_prompt:  promptToSend,
          chat_history: chatHistory.length > 0 ? chatHistory : null,
          template_id:  selectedTemplate,
        }),
      })
      if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: 'Unknown error' }))
        throw new Error(err.detail ?? `HTTP ${res.status}`)
      }
      const data: CopilotResponse = await res.json()

      // warning / rejected — surface the agent's message as a chat bubble
      if (data.status === 'warning' || data.status === 'rejected') {
        setCopilotFeedback({ status: data.status, message: data.message ?? '' })
        return
      }

      // success — push current state onto history stack before overwriting
      const promptText = promptToSend
      setEditHistory(prev => [...prev, {
        cvData:      cvState.cvData,
        pdfB64:      cvState.pdfB64,
        matchScore:  matchScore,
        chatHistory: chatHistory,
      }])

      // append user turn + assistant acknowledgement to chat history
      setChatHistory(prev => [
        ...prev,
        { role: 'user',      content: promptText },
        { role: 'assistant', content: data.message ?? A.errors.edit_applied },
      ])

      const serverCvData = (data.cv_data ?? {}) as Record<string, unknown>

      // ── Optimistic pass ────────────────────────────────────────────────
      // data.patch is the RFC 6902 diff from the cv_data we SENT to the
      // cv_data the server returned (resumes.py recomputes it at the route
      // boundary, after static-section re-injection and any refine pass, so
      // it describes the final document). Applying it to the document we sent
      // touches only the paths that actually moved, instead of re-deriving the
      // whole CV from scratch.
      const optimistic = applyCvPatch(cvState.cvData, data.patch)
      if (optimistic.ok && optimistic.opsApplied > 0) {
        setCvState(prev => (prev ? { ...prev, cvData: optimistic.doc } : prev))
        setParsedCv(parseCv(optimistic.doc).data)
      }

      // ── Reconcile — the server is authoritative, unconditionally ────────
      // The optimistic document is kept ONLY when it is structurally identical
      // to the server's; otherwise the server's replaces it outright. This is
      // also the check that keeps an empty `patch` honest: `diff_cv()` returns
      // [] both when nothing changed and when the diff threw, and those look
      // the same on the wire. Comparing the result against cv_data is what
      // tells them apart — a no-op patch alongside a changed cv_data lands
      // here and reconciles, rather than being trusted as "no change".
      const converged = optimistic.ok && jsonEqual(optimistic.doc, serverCvData)
      if (converged) {
        setCvState({ cvData: optimistic.doc, pdfB64: data.pdf_b64 ?? '' })
      } else {
        if (!optimistic.ok) {
          console.warn('[copilot] patch did not apply locally — falling back to cv_data:', optimistic.error)
        } else if (optimistic.opsApplied > 0) {
          console.warn('[copilot] patch result diverged from cv_data — server wins')
        }
        setCvState({ cvData: serverCvData, pdfB64: data.pdf_b64 ?? '' })
        setParsedCv(parseCv(serverCvData).data)
      }

      setIsDirty(false)
      setHasUnsavedDraft(true)   // Copilot edits are draft-only — backend no longer auto-persists them
      copilotPromptRef.current = ''
      setCopilotPrompt('')
      setCopilotFeedback(null)

      // Always recompute the score from the freshly edited cv_data via the
      // dedicated endpoint.  Do not rely on the copilot response's match_score
      // field — if backend score computation failed silently (exception caught),
      // match_score is null and the old score would persist in the UI.
      setIsScoreLoading(true)
      fetchMatchScore(job.id, serverCvData, false)
        .then(score => setMatchScore(score))
        .catch(() => { if (data.match_score) setMatchScore(data.match_score) })
        .finally(() => setIsScoreLoading(false))
    } catch (e: unknown) {
      setCopilotError(e instanceof Error ? e.message : A.errors.copilot_failed)
    } finally {
      setIsCopilotBusy(false)
    }
    // `matchScore` is a real dependency, not lint appeasement. It is captured
    // above into editHistory as the PRE-edit score, which is what Undo must
    // restore alongside the pre-edit CV. Without it here the callback was only
    // rebuilt when cvState/chatHistory changed — both of which update
    // synchronously with the edit, while setMatchScore lands later from the
    // async fetchMatchScore below. So the closure kept the score from one edit
    // earlier: edit twice and Undo restored the right CV with the previous
    // edit's score.
  }, [cvState, isCopilotBusy, job.id, chatHistory, matchScore, selectedTemplate, A.errors.copilot_failed, A.errors.edit_applied])

  const handleUndo = useCallback(() => {
    setEditHistory(prev => {
      if (prev.length === 0) return prev
      const last = prev[prev.length - 1]
      setCvState({ cvData: last.cvData, pdfB64: last.pdfB64 })
      setParsedCv(parseCv(last.cvData).data)
      setMatchScore(last.matchScore)
      setChatHistory(last.chatHistory)
      setIsDirty(false)
      setCopilotFeedback(null)
      // Undoing back past the first Copilot edit restores the pre-edit
      // baseline (what's actually persisted) — nothing left to save.
      setHasUnsavedDraft(prev.length > 1)
      return prev.slice(0, -1)
    })
  }, [])

  const handleApprove = useCallback(async () => {
    setPhase('applying')
    // Fire mark-applied to backend (non-blocking — UI doesn't wait on it)
    markJobApplied(job.id).catch(() => { /* silently ignore; user can mark from feed */ })
    await new Promise(r => setTimeout(r, 700))
    onApplied?.(job.id)
    onClose()
  }, [job.id, onApplied, onClose])

  const handleRegenerate = useCallback(() => {
    setGkMessage('')
    setError('')
    setCvState(null)
    setMissingReqs([])
    setAnswers({})
    setParsedCv(null)
    setIsDirty(false)
    setIsEditMode(false)
    setIsScoreLoading(false)
    setMatchScore(null)
    callTailor(undefined, true)  // force=true bypasses the persisted cache
  }, [callTailor])

  // Escape leaves the preview, like any dialog — but not while typing: in the
  // live editor or the copilot box it would throw away the edit in progress.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.defaultPrevented) return
      const t = e.target as HTMLElement | null
      if (t && (t.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(t.tagName))) return
      onClose()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [onClose])

  // ── Render ────────────────────────────────────────────────────────────────
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center md:p-4"
      style={{ background: 'rgba(15,23,42,0.55)', backdropFilter: 'blur(4px)' }}>
      {/* Phones: full screen, panes stacked and the whole sheet scrolls — side
          by side, the 38% controls pane was ~140px wide and its title, score
          and buttons were crushed. md+: the two-pane dialog. */}
      <div className="relative flex flex-col md:flex-row w-full h-[100dvh] md:h-[min(90vh,760px)] md:max-w-[min(64rem,calc(100vw-2rem))] md:rounded-2xl overflow-y-auto md:overflow-hidden animate-modal-in"
        style={{
          background: TOKENS.color.surface,
          boxShadow:  '0 24px 64px rgba(15,23,42,0.22)',
        }}>

        {/* Close. Testers had to refresh the page to leave: once the CV
            rendered, the Download PDF button was drawn over this corner, and
            on phones the button scrolled away with the sheet. It is now fixed
            on phones, sits above everything, and Download moved aside. */}
        <button onClick={onClose}
          className="fixed md:absolute top-3 end-3 z-30 w-10 h-10 md:w-8 md:h-8 rounded-full flex items-center justify-center bg-white/95 backdrop-blur border border-slate-200 text-slate-600 hover:text-slate-900 hover:bg-white transition"
          style={{ boxShadow: '0 1px 2px rgba(15,23,42,.08), 0 4px 12px rgba(15,23,42,.08)' }}
          aria-label={A.close_preview}>
          <XIcon s={16} />
        </button>

        {/* ═══ LEFT PANE — 38% ═══════════════════════════════════════════════ */}
        {/* min-w-0 is load-bearing: without it, a flex item defaults to
            min-width:auto, so any child with intrinsic width wider than 38%
            (e.g. an unwrapped row of chips/badges) forces this pane wider
            than its box instead of scrolling/wrapping inside it — the modal's
            own overflow-hidden then clips whatever spilled past the left
            edge instead of containing it. */}
        <div className="flex flex-col w-full md:w-[38%] min-w-0 shrink-0 md:overflow-y-auto overflow-x-hidden border-b md:border-b-0 md:border-r"
          style={{ borderColor: TOKENS.color.line, padding: '24px 20px 24px 24px' }}>

          <button onClick={onClose}
            className="self-start -ms-1 mb-3 flex items-center gap-1 min-h-[36px] px-1 rounded-lg text-[12.5px] font-medium text-slate-500 hover:text-teal-700 transition">
            <span aria-hidden="true" className="rtl:rotate-180">←</span> {A.back_to_jobs}
          </button>
          <div className="mb-1 pe-10 md:pe-0">
            <h2 className="text-[16px] font-semibold text-slate-900 tracking-tight">
              {A.title}
            </h2>
            <p className="text-[12.5px] text-slate-500 mt-0.5">
              {A.subtitle}
            </p>
          </div>

          <div className="my-4 border-t" style={{ borderColor: TOKENS.color.lineSoft }} />

          <JobInfoCard job={job} />

          {/* B2C — match score + template selector (preview phase only) */}
          {phase === 'preview' && matchScore && (
            <>
              <MatchScorePanel
                score={matchScore}
                isLoading={isLoading || isScoreLoading}
                baselineScore={job.score}
              />
              {templates.length > 0 && (
                <TemplateSelectorBar
                  templates={templates}
                  selectedId={selectedTemplate}
                  onSelect={handleSelectTemplate}
                  isLoading={isLoading}
                  renderingId={renderingTemplate}
                  defaultId={defaultTemplateId}
                  onSetDefault={handleSetDefaultTemplate}
                />
              )}

              {hasUnsavedDraft && (
                <div style={{
                  display: 'flex', flexDirection: 'column', gap: 6,
                  marginTop: 4, marginBottom: 12,
                  padding: '8px 12px', borderRadius: 10,
                  // oklch(...) pair matches ErrorBanner above and the copilot
                  // rejection banner below — this file's one soft-danger
                  // convention, not a one-off color.
                  border: saveDraftError ? '1px solid oklch(0.91 0.04 25)' : `1px solid ${TOKENS.color.line}`,
                  background: saveDraftError ? 'oklch(0.97 0.02 25)' : TOKENS.color.primarySoft,
                }}>
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10 }}>
                    <span style={{ fontSize: 11.5, color: TOKENS.color.ink2 }}>
                      {A.unsaved_draft}
                    </span>
                    <button
                      onClick={handleSaveDraft}
                      disabled={isSavingDraft}
                      style={{
                        flexShrink: 0,
                        fontSize: 11.5, fontWeight: 700,
                        color: '#fff', background: TOKENS.color.primary,
                        border: 'none', borderRadius: 8,
                        padding: '6px 12px',
                        cursor: isSavingDraft ? 'default' : 'pointer',
                        opacity: isSavingDraft ? 0.6 : 1,
                      }}
                    >
                      {isSavingDraft ? A.saving : A.save_to_profile}
                    </button>
                  </div>
                  {saveDraftError && (
                    <span style={{ fontSize: 11, color: TOKENS.color.danger }}>
                      ✕ {saveDraftError}
                    </span>
                  )}
                </div>
              )}
            </>
          )}

          {/* ── CV Copilot chat (preview phase, PDF view only) ── */}
          {phase === 'preview' && !isEditMode && (
            <div style={{
              borderRadius: 10,
              border: `1px solid ${TOKENS.color.line}`,
              background: 'white',
              padding: '11px 13px 12px',
              marginBottom: 12,
            }}>
              <p style={{ fontSize: 11, fontWeight: 700, color: TOKENS.color.primary, marginBottom: 7, letterSpacing: '0.4px', textTransform: 'uppercase' }}>
                {C.cv_copilot}
              </p>

              {/* Agent feedback bubble (warning / rejected) */}
              {copilotFeedback && (
                <div style={{
                  borderRadius: 7,
                  padding: '8px 10px',
                  marginBottom: 8,
                  fontSize: 11.5,
                  lineHeight: 1.5,
                  background: copilotFeedback.status === 'warning'
                    ? 'oklch(0.97 0.04 80)'
                    : 'oklch(0.97 0.02 25)',
                  border: `1px solid ${copilotFeedback.status === 'warning'
                    ? 'oklch(0.88 0.07 80)'
                    : 'oklch(0.90 0.05 25)'}`,
                  color: copilotFeedback.status === 'warning'
                    ? 'oklch(0.38 0.12 60)'
                    : TOKENS.color.danger,
                }}>
                  <span style={{ fontWeight: 700 }}>
                    {copilotFeedback.status === 'warning' ? '⚠ ' : '✕ '}
                  </span>
                  {copilotFeedback.message}
                </div>
              )}

              <textarea
                value={copilotPrompt}
                onChange={e => {
                  copilotPromptRef.current = e.target.value
                  setCopilotPrompt(e.target.value)
                  setCopilotError('')
                  if (copilotFeedback) setCopilotFeedback(null)
                }}
                // onInput fires on every character including Hebrew IME composition,
                // before React's synthetic onChange resolves the committed value.
                // This keeps the ref current during mid-composition keystrokes.
                onInput={e => { copilotPromptRef.current = (e.target as HTMLTextAreaElement).value }}
                // onCompositionEnd fires when the IME commits the composed word
                // (e.g. Hebrew, Arabic, CJK). Sync the ref with the final value.
                onCompositionEnd={e => { copilotPromptRef.current = (e.target as HTMLTextAreaElement).value }}
                onKeyDown={e => { if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) handleCopilotSubmit() }}
                placeholder={A.copilot_placeholder}
                rows={3}
                disabled={isCopilotBusy}
                style={{
                  width: '100%', display: 'block',
                  fontSize: 11.5, color: TOKENS.color.ink, lineHeight: 1.5,
                  background: isCopilotBusy ? 'oklch(0.97 0 0)' : 'oklch(0.98 0 0)',
                  border: `1px solid ${copilotError ? TOKENS.color.danger : TOKENS.color.line}`,
                  borderRadius: 7, padding: '7px 9px',
                  resize: 'none', outline: 'none',
                  fontFamily: 'inherit',
                  transition: 'opacity 0.15s',
                  opacity: isCopilotBusy ? 0.6 : 1,
                }}
              />
              {copilotError && (
                <p style={{ fontSize: 10.5, color: TOKENS.color.danger, marginTop: 4 }}>
                  {copilotError}
                </p>
              )}
              <button
                onClick={handleCopilotSubmit}
                disabled={!copilotPrompt.trim() || isCopilotBusy}
                style={{
                  marginTop: 7,
                  width: '100%', height: 32,
                  borderRadius: 20,
                  fontSize: 12, fontWeight: 600,
                  color: 'white',
                  background: isCopilotBusy ? TOKENS.color.muted : TOKENS.color.primary,
                  border: 'none', cursor: isCopilotBusy ? 'default' : 'pointer',
                  display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 6,
                  transition: 'opacity 0.15s',
                  opacity: !copilotPrompt.trim() || isCopilotBusy ? 0.55 : 1,
                }}
              >
                {isCopilotBusy ? <><Spinner size={12} /> {A.copilot_editing}</> : A.apply_edit}
              </button>
              <p style={{ fontSize: 10, color: TOKENS.color.muted, marginTop: 6, textAlign: 'center' }}>
                {A.submit_hint}
              </p>

              {/* Undo — only visible after at least one successful edit */}
              {editHistory.length > 0 && (
                <button
                  onClick={handleUndo}
                  disabled={isCopilotBusy}
                  style={{
                    marginTop: 6,
                    width: '100%', height: 28,
                    borderRadius: 20,
                    fontSize: 11, fontWeight: 500,
                    color: TOKENS.color.ink2,
                    background: 'transparent',
                    border: `1px solid ${TOKENS.color.line}`,
                    cursor: isCopilotBusy ? 'default' : 'pointer',
                    display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 4,
                    opacity: isCopilotBusy ? 0.4 : 1,
                    transition: 'opacity 0.15s',
                  }}
                >
                  ↺ {A.undo_last}
                  <span style={{ fontSize: 10, color: TOKENS.color.muted }}>
                    ({editHistory.length})
                  </span>
                </button>
              )}
            </div>
          )}

          {/* Banners */}
          {error     && <ErrorBanner     message={error}     />}
          {gkMessage && <GatekeeperBanner message={gkMessage} />}

          {/* Missing-data form (sits above the spacer when active) */}
          {phase === 'missing_data' && missingReqs.length > 0 && (
            <MissingDataForm
              requests={missingReqs}
              answers={answers}
              onChange={handleAnswerChange}
              onSubmit={handleSubmitInfo}
              onSkip={handleSkipInfo}
              submitting={false}
            />
          )}

          <div className="flex-1" />

          {/* ── Action area ── */}

          {phase === 'idle' && (
            <div className="space-y-2.5">
              {cvLanguagePicker(A.cv_language)}

              <button onClick={handleGenerate}
                className="w-full h-10 rounded-full text-[13.5px] font-semibold text-white flex items-center justify-center gap-2 transition active:scale-[0.98]"
                style={{ background: TOKENS.color.primary }}>
                <WandIcon s={15} /> {A.generate_cv}
              </button>
            </div>
          )}

          {phase === 'generating' && (
            <div className="flex items-center justify-center gap-2 h-10 text-[13px] text-slate-500">
              <Spinner size={16} /> {A.loading_statuses[loadingStatusIdx]}
            </div>
          )}

          {phase === 'missing_data' && (
            /* Form is rendered above — just show a subtle status hint here */
            <p className="text-center text-[11.5px] text-slate-400">
              {A.fill_form}
            </p>
          )}

          {(phase === 'preview' || phase === 'revising') && (
            <div className="space-y-2.5">
              {/* Language first: the CV on screen is in one language, and the
                  other is one tap away as a new version. */}
              {cvLanguagePicker(A.cv_language, A.cv_language_regen_hint)}
              {shownLang && cvLang !== shownLang && !availableLangs.includes(cvLang) && (
                <button onClick={handleRegenerate} disabled={isLoading || isCopilotBusy}
                  className="w-full h-10 rounded-full text-[13.5px] font-semibold text-white flex items-center justify-center gap-2 transition disabled:opacity-60 active:scale-[0.98]"
                  style={{ background: TOKENS.color.primary }}>
                  <WandIcon s={15} />
                  {A.create_lang_version.replace('{lang}', languageName(cvLang, locale))}
                </button>
              )}

              {/* Edit / Preview toggle */}
              {/* Also disabled while Copilot is in flight. The Copilot panel
                  only renders in PDF view, so the user can never be *inside*
                  the editor when a request starts — but nothing stopped them
                  from entering it while one was pending, typing into a bullet,
                  and having the reconcile above replace parsedCv wholesale a
                  second later. Closing the door is the fix; there is no merge
                  that could recover the keystrokes after the fact. */}
              <button
                onClick={() => setIsEditMode(m => !m)}
                disabled={isLoading || isCopilotBusy}
                className="w-full h-9 rounded-full text-[12.5px] font-medium flex items-center justify-center gap-1.5 border transition disabled:opacity-50"
                style={{
                  color:      isEditMode ? TOKENS.color.primary : TOKENS.color.ink2,
                  borderColor: isEditMode ? TOKENS.color.primary : TOKENS.color.line,
                  background:  isEditMode ? TOKENS.color.primarySoft : 'white',
                }}
              >
                {isEditMode ? A.back_to_preview : A.edit_cv}
              </button>

              <button onClick={handleApprove} disabled={isLoading}
                className="w-full h-10 rounded-full text-[13.5px] font-semibold text-white flex items-center justify-center gap-1.5 transition disabled:opacity-60 active:scale-[0.98]"
                style={{ background: TOKENS.color.success }}>
                <CheckIcon s={15} /> {A.approve_apply}
              </button>

              {/* Same reason: regenerating clears cvState, which the pending
                  Copilot response would then write straight back over. */}
              <button onClick={handleRegenerate} disabled={isLoading || isCopilotBusy}
                className="w-full flex items-center justify-center gap-1 text-[11.5px] text-slate-400 hover:text-slate-600 transition disabled:opacity-40">
                <RefreshIcon s={12} /> {A.regenerate}
              </button>
            </div>
          )}

          {phase === 'applying' && (
            <div className="flex items-center justify-center gap-2 h-10 text-[13px] text-slate-500">
              <Spinner size={16} /> {A.submitting}
            </div>
          )}
        </div>

        {/* ═══ RIGHT PANE — PDF preview, 62% ════════════════════════════════ */}
        <div className="flex-1 flex items-center justify-center relative min-h-[50vh] md:min-h-0"
          style={{ background: TOKENS.color.bg }}>

          {/* Loading overlay — keeps stale PDF visible during generation / revision / copilot */}
          {(phase === 'generating' || phase === 'revising' || isCopilotBusy) && (
            <div className="absolute inset-0 z-10 flex flex-col items-center justify-center gap-3"
              style={{ background: 'rgba(248,250,252,0.82)', backdropFilter: 'blur(3px)' }}>
              <Spinner size={32} />
              <p className="text-[13px] text-slate-500 font-medium">
                {isCopilotBusy ? A.copilot_editing : phase === 'generating' ? A.loading_statuses[loadingStatusIdx] : A.evaluating}
              </p>
            </div>
          )}

          {/* Missing-data overlay — no PDF yet, show a placeholder message */}
          {phase === 'missing_data' && !cvState && (
            <div className="flex flex-col items-center gap-3 text-center px-10">
              <div className="w-14 h-14 rounded-2xl flex items-center justify-center"
                style={{ background: 'oklch(0.97 0.03 80)' }}>
                <InfoIcon s={24} />
              </div>
              <p className="text-[13.5px] font-semibold text-slate-700">
                {missingReqs.length === 1 ? A.one_detail : A.n_details.replace('{n}', String(missingReqs.length))}
              </p>
              <p className="text-[12.5px] text-slate-400 leading-relaxed max-w-xs">
                {missingReqs.length === 1 ? A.answer_hint_one : A.answer_hint_many}
              </p>
            </div>
          )}

          {cvState && !isEditMode && (
            <div className="absolute top-3 end-14 z-10 hidden md:flex flex-col items-end gap-1.5">
              <button
                onClick={handleDownloadPdf}
                disabled={isDownloading}
                title={A.download_title}
                className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-[12.5px] font-semibold
                           bg-white/95 backdrop-blur border border-slate-200 text-slate-700
                           hover:bg-white hover:border-teal-300 hover:text-teal-700
                           disabled:opacity-60 disabled:cursor-not-allowed transition-colors"
                style={{ boxShadow: '0 1px 2px rgba(15,23,42,.06), 0 4px 12px rgba(15,23,42,.06)' }}
              >
                {isDownloading ? A.preparing : A.download_pdf}
              </button>
              {isDownloading && (
                <div className="bg-white/95 backdrop-blur px-3 py-2 rounded-lg border border-slate-200">
                  <RenderWait active compact />
                </div>
              )}
              {downloadError && (
                <span className="max-w-[240px] text-right text-[11.5px] leading-snug text-rose-600
                                 bg-white/95 backdrop-blur px-2 py-1 rounded-md border border-rose-200">
                  {downloadError}
                </span>
              )}
            </div>
          )}

          {restoredDraft && isEditMode && (
            <p role="status" className="mb-3 rounded-xl px-3.5 py-3 text-[13px] text-teal-900 bg-teal-50">
              {A.restored_draft}
            </p>
          )}
          {cvState && isEditMode && parsedCv ? (
            <LiveEditor
              cv={parsedCv}
              onChange={handleCvDataChange}
              onReset={handleEditorReset}
              isDirty={isDirty}
              isSaving={isSaving}
              onSave={handleEditorSave}
              saveError={saveError}
            />
          ) : cvState ? (
            <>
              {/* Mobile browsers don't render a PDF inside an iframe (Android
                  Chrome shows nothing, iOS only the first page), so phones get
                  a download card instead of a blank preview. */}
              {(renderingTemplate || switchingLang) && (
                <div className="absolute inset-0 z-10 flex flex-col items-center justify-center gap-3 bg-white/75 backdrop-blur-[1px]">
                  <span className="flex items-center gap-2 text-[13px] font-medium text-slate-600">
                    <Spinner size={16} /> {C.applying_template}
                  </span>
                  <RenderWait active />
                </div>
              )}
              <iframe
                key={cvState.pdfB64.slice(-16)}
                src={pdfDataUrl(cvState.pdfB64)}
                title={A.title}
                className="hidden md:block w-full h-full"
                style={{ border: 'none' }}
              />
              <div className="md:hidden flex flex-col items-center gap-3 text-center px-8 py-10">
                <p className="text-[14px] font-semibold text-slate-700">{A.mobile_ready_title}</p>
                <p className="text-[12.5px] text-slate-500 leading-relaxed">{A.mobile_ready_body}</p>
                <button
                  onClick={handleDownloadPdf}
                  disabled={isDownloading}
                  className="h-11 px-6 rounded-full text-[14px] font-semibold text-white disabled:opacity-60"
                  style={{ background: TOKENS.color.primary }}
                >
                  {isDownloading ? A.preparing : A.download_pdf}
                </button>
                {isDownloading && <RenderWait active compact />}
                {downloadError && (
                  <span className="text-[12px] text-rose-600">{downloadError}</span>
                )}
              </div>
            </>
          ) : null}

          {!cvState && phase !== 'missing_data' && phase !== 'generating' && (
            <EmptyPreview />
          )}
        </div>

      </div>
    </div>
  )
}
