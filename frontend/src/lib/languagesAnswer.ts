// The answer to the core_languages question (ApplierPreview): a JSON list of
// {language, level}, levels being the five the profile and the CV use.

export const LANGUAGE_LEVELS = ['Native', 'Fluent', 'Professional Working', 'Limited Working', 'Elementary'] as const
export type LanguageRow = { language: string; level: string }

export function parseLanguageRows(value: string): LanguageRow[] {
  try {
    const rows = JSON.parse(value)
    if (Array.isArray(rows) && rows.length) {
      return rows.map(r => ({ language: String(r?.language ?? ''), level: String(r?.level ?? '') }))
    }
  } catch { /* empty or typed text: start with one blank row */ }
  return [{ language: '', level: '' }]
}

/** At least one language with a level, and no language left without one. */
export function languagesComplete(value: string): boolean {
  const rows = parseLanguageRows(value)
  return rows.some(r => r.language.trim() && r.level) && rows.every(r => !r.language.trim() || r.level)
}
