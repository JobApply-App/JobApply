'use client'

// Languages and their level: the core_languages question before a CV
// (ApplierPreview) and the languages card on the Profile page. Every CV lists
// the candidate's languages and level (founder, 2026-12-03). The value is a
// JSON list; levels are the five the profile and the CV use, so nothing is
// guessed from free text.

import { useI18n } from '@/contexts/I18nContext'
import { LANGUAGE_LEVELS, parseLanguageRows, type LanguageRow } from '@/lib/languagesAnswer'

export function LanguagesAnswer({ value, onChange, disabled, size = 'sm' }: {
  value: string
  onChange: (value: string) => void
  disabled: boolean
  /** sm in the applier's dense form; md on the Profile page (16px: no zoom on iOS). */
  size?: 'sm' | 'md'
}) {
  const A = useI18n().t.applier
  const rows = parseLanguageRows(value)
  const set = (next: LanguageRow[]) => onChange(JSON.stringify(next))
  const text = size === 'md' ? 'text-[16px] h-11 px-3' : 'text-[12.5px] px-3 py-2'
  const field = `rounded-lg border border-slate-200 bg-slate-50 ${text} text-slate-800 placeholder-slate-400 focus:outline-none focus:ring-2 focus:ring-teal-200 disabled:opacity-60`
  return (
    <div className={`flex flex-col ${size === 'md' ? 'gap-4 sm:gap-2' : 'gap-2'}`}>
      {rows.map((r, i) => (
        <div key={i} className={`flex gap-2 items-center ${size === 'md' ? 'flex-wrap gap-y-1.5 sm:flex-nowrap' : ''}`}>
          <input
            dir="auto"
            value={r.language}
            maxLength={20}
            onChange={e => set(rows.map((x, j) => j === i ? { ...x, language: e.target.value } : x))}
            placeholder={A.lang_name_placeholder}
            aria-label={A.lang_name_placeholder}
            disabled={disabled}
            className={`${field} ${size === 'md' ? 'basis-full sm:basis-auto' : ''} flex-1 min-w-0`}
          />
          <select
            value={r.level}
            onChange={e => set(rows.map((x, j) => j === i ? { ...x, level: e.target.value } : x))}
            aria-label={A.lang_level_placeholder}
            disabled={disabled}
            className={`${field} ${size === 'md' ? 'flex-1 sm:flex-none sm:w-[240px]' : 'w-[44%] shrink-0'}`}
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
          className={`self-start ${size === 'md' ? 'text-[14px]' : 'text-[12px]'} font-medium text-teal-700 hover:text-teal-900 disabled:opacity-60`}
        >
          {A.lang_add}
        </button>
      )}
    </div>
  )
}
