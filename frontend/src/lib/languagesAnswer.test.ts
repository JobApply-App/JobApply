import { describe, expect, it } from 'vitest'
import { languagesComplete, parseLanguageRows } from './languagesAnswer'

describe('core_languages answer', () => {
  it('starts with one blank row', () => {
    expect(parseLanguageRows('')).toEqual([{ language: '', level: '' }])
  })
  it('needs a language with a level, and no language without one', () => {
    expect(languagesComplete('')).toBe(false)
    expect(languagesComplete(JSON.stringify([{ language: 'Hebrew', level: '' }]))).toBe(false)
    expect(languagesComplete(JSON.stringify([{ language: 'Hebrew', level: 'Native' }]))).toBe(true)
    expect(languagesComplete(JSON.stringify([
      { language: 'Hebrew', level: 'Native' }, { language: 'English', level: '' }]))).toBe(false)
    expect(languagesComplete(JSON.stringify([
      { language: 'Hebrew', level: 'Native' }, { language: '', level: '' }]))).toBe(true)
  })
})
