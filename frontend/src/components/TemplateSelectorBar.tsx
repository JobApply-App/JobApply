'use client'

import { useI18n } from '@/contexts/I18nContext'
import { TOKENS } from '@/lib/tokens'
import type { TemplateInfo } from '@/lib/apiTypes'

// ── Visual mini-thumbnails drawn via SVG (no images required) ─────────────────
// Each one sketches its design's own colours, so they stay the same whether
// or not the tile is selected (the tile's border marks the selection).

function Lines({ x, ys, w, fill, opacity = 0.3 }: { x: number; ys: number[]; w: number; fill: string; opacity?: number }) {
  return (
    <>
      {ys.map((y, i) => (
        <rect key={i} x={x} y={y} width={i % 3 === 2 ? w * 0.65 : w} height={1} rx={0.4} fill={fill} opacity={opacity} />
      ))}
    </>
  )
}

function Frame({ bg, children }: { bg: string; children: React.ReactNode }) {
  return (
    <svg width={48} height={62} viewBox="0 0 48 62" style={{ borderRadius: 3 }}
      fill="none" xmlns="http://www.w3.org/2000/svg">
      <rect width={48} height={62} fill={bg} />
      {children}
    </svg>
  )
}

function DiagonalThumb() {
  return (
    <Frame bg="#fff">
      <defs>
        <linearGradient id="thumb-diag" x1="0" y1="0" x2="1" y2="0.4">
          <stop offset="0" stopColor="#BE185D" /><stop offset="1" stopColor="#F97316" />
        </linearGradient>
      </defs>
      <polygon points="0,0 48,0 48,11 0,16" fill="url(#thumb-diag)" />
      <rect x={4} y={4} width={22} height={3} rx={1} fill="#fff" />
      <rect x={4} y={21} width={14} height={1.6} rx={0.5} fill="#BE185D" />
      <rect x={4} y={23.2} width={14} height={0.8} fill="#FDBA74" />
      <Lines x={4} ys={[27, 31, 35, 39]} w={40} fill="#1B1F23" />
      <rect x={4} y={44} width={12} height={1.6} rx={0.5} fill="#BE185D" />
      <Lines x={4} ys={[49, 53, 57]} w={40} fill="#1B1F23" />
    </Frame>
  )
}

function MintThumb() {
  return (
    <Frame bg="#E9F7F0">
      <rect x={3} y={3} width={42} height={12} rx={3} fill="#14532D" />
      <circle cx={42} cy={4} r={7} fill="#4ADE80" opacity={0.3} />
      <rect x={7} y={6.5} width={18} height={2.5} rx={1} fill="#fff" />
      <rect x={7} y={10.5} width={12} height={1.2} rx={0.5} fill="#BBF7D0" />
      <rect x={3} y={18} width={42} height={41} rx={3} fill="#fff" />
      <rect x={7} y={22} width={12} height={1.6} rx={0.5} fill="#14532D" />
      <rect x={33} y={26} width={8} height={2} rx={1} fill="#DCFCE7" />
      <Lines x={7} ys={[30, 34, 38, 42]} w={34} fill="#1B1F23" />
      <rect x={7} y={47} width={10} height={1.6} rx={0.5} fill="#14532D" />
      <Lines x={7} ys={[51, 55]} w={34} fill="#1B1F23" />
    </Frame>
  )
}

function MidnightThumb() {
  return (
    <Frame bg="#fff">
      <rect width={48} height={14} fill="#172A46" />
      <rect x={4} y={4} width={20} height={3} rx={1} fill="#fff" />
      <rect x={4} y={9} width={13} height={1.2} rx={0.5} fill="#AFC6F2" />
      <Lines x={32} ys={[4, 7, 10]} w={12} fill="#DCE6F7" opacity={0.7} />
      <rect x={4} y={19} width={11} height={1.4} rx={0.5} fill="#3346B0" />
      <rect x={17} y={19.5} width={27} height={0.6} fill="#C9D3EC" />
      <Lines x={4} ys={[24, 28, 32, 36, 40]} w={40} fill="#1B1F23" />
      <rect x={4} y={45} width={11} height={1.4} rx={0.5} fill="#3346B0" />
      <rect x={17} y={45.5} width={27} height={0.6} fill="#C9D3EC" />
      <Lines x={4} ys={[50, 54, 58]} w={40} fill="#1B1F23" />
    </Frame>
  )
}

function EspressoThumb() {
  return (
    <Frame bg="#FBF6EF">
      <rect x={10} y={4} width={28} height={3} rx={0.5} fill="#3B2A1E" />
      <rect x={16} y={9} width={16} height={1.2} rx={0.5} fill="#6B5444" />
      <rect x={4} y={12.5} width={40} height={4} rx={1.5} fill="#3B2A1E" />
      <rect x={4} y={21} width={12} height={1.4} rx={0.5} fill="#3B2A1E" />
      <rect x={18} y={21.5} width={26} height={0.6} fill="#3B2A1E" />
      <Lines x={4} ys={[26, 30, 34, 38, 42]} w={40} fill="#2E2620" />
      <rect x={4} y={47} width={12} height={1.4} rx={0.5} fill="#3B2A1E" />
      <rect x={18} y={47.5} width={26} height={0.6} fill="#3B2A1E" />
      <Lines x={4} ys={[52, 56]} w={40} fill="#2E2620" />
    </Frame>
  )
}

function SageThumb() {
  return (
    <Frame bg="#fff">
      <rect width={16} height={62} fill="#DCE4D8" />
      <rect width={48} height={13} fill="#DCE4D8" />
      <rect x={3} y={4} width={22} height={3.2} rx={0.5} fill="#25352A" />
      <rect x={3} y={9} width={12} height={1.2} rx={0.5} fill="#4E6B54" />
      <rect x={3} y={17} width={8} height={1.4} rx={0.5} fill="#25352A" />
      <Lines x={3} ys={[21, 24, 27, 33, 36]} w={10} fill="#25352A" opacity={0.35} />
      <rect x={19} y={17} width={12} height={1.6} rx={0.5} fill="#25352A" />
      <rect x={19} y={19.6} width={26} height={0.5} fill="#B9C8B4" />
      <Lines x={19} ys={[23, 27, 31, 35, 39, 43, 47, 51, 55]} w={26} fill="#1E2A22" />
    </Frame>
  )
}

function AtsCleanThumb() {
  return (
    <Frame bg="#fff">
      <rect x={4} y={4} width={22} height={3} rx={0.5} fill="#000" />
      <rect x={4} y={9} width={30} height={1.1} rx={0.4} fill="#000" opacity={0.5} />
      <rect x={4} y={15} width={14} height={1.4} rx={0.5} fill="#000" />
      <rect x={4} y={17.3} width={40} height={0.5} fill="#000" />
      <Lines x={4} ys={[21, 25, 29, 33, 37]} w={40} fill="#000" opacity={0.28} />
      <rect x={4} y={42} width={12} height={1.4} rx={0.5} fill="#000" />
      <rect x={4} y={44.3} width={40} height={0.5} fill="#000" />
      <Lines x={4} ys={[48, 52, 56]} w={40} fill="#000" opacity={0.28} />
    </Frame>
  )
}

const THUMBS: Record<string, () => React.JSX.Element> = {
  diagonal:  DiagonalThumb,
  mint:      MintThumb,
  midnight:  MidnightThumb,
  espresso:  EspressoThumb,
  sage:      SageThumb,
  ats_clean: AtsCleanThumb,
}

// ── Component ─────────────────────────────────────────────────────────────────

export interface TemplateSelectorBarProps {
  templates:        TemplateInfo[]
  selectedId:       string
  onSelect:         (id: string) => void
  isLoading?:       boolean
  /** Template whose preview is being rendered right now (spinner on its tile). */
  renderingId?:     string | null
  /** The user's default design (every new CV opens in it). */
  defaultId?:       string
  onSetDefault?:    (id: string) => void
}

export function TemplateSelectorBar({
  templates, selectedId, onSelect, isLoading, renderingId = null, defaultId, onSetDefault,
}: TemplateSelectorBarProps) {
  const C = useI18n().t.common
  return (
    <div style={{ marginBottom: 14 }}>
      <p style={{
        fontSize: 10.5, fontWeight: 600, color: TOKENS.color.ink2,
        textTransform: 'uppercase', letterSpacing: '0.7px', marginBottom: 8,
      }}>
        {C.template}
      </p>
      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
        {templates.map(t => {
          const Thumb = THUMBS[t.id]
          const active = t.id === selectedId
          const rendering = renderingId === t.id
          const busy = isLoading || (renderingId !== null && !rendering)
          return (
            <button
              key={t.id}
              onClick={() => !busy && !rendering && onSelect(t.id)}
              disabled={busy || rendering}
              aria-busy={rendering}
              title={t.description}
              style={{
                flex: '1 1 60px',
                display: 'flex', flexDirection: 'column', alignItems: 'center',
                gap: 5, padding: '7px 4px 6px',
                borderRadius: 10,
                border: active
                  ? `2px solid ${TOKENS.color.primary}`
                  : `1.5px solid ${TOKENS.color.line}`,
                background: active ? TOKENS.color.primarySoft : '#fff',
                cursor: busy || rendering ? 'default' : 'pointer',
                opacity: busy ? 0.55 : 1,
                transition: 'border-color 0.15s, background 0.15s',
                position: 'relative',
              }}
            >
              {Thumb && <Thumb />}
              {rendering && (
                <span
                  aria-hidden="true"
                  className="animate-spin"
                  style={{
                    position: 'absolute', top: 10, left: '50%', marginLeft: -9,
                    width: 18, height: 18, borderRadius: '50%',
                    border: `2px solid ${TOKENS.color.primarySoft}`,
                    borderTopColor: TOKENS.color.primary,
                  }}
                />
              )}
              <span style={{
                fontSize: 10, fontWeight: active ? 700 : 500,
                color: active ? TOKENS.color.primary : TOKENS.color.muted,
                lineHeight: 1,
              }}>
                {t.name}
              </span>
              {active && (
                <span style={{
                  position: 'absolute', top: 4, right: 4,
                  width: 8, height: 8, borderRadius: '50%',
                  background: TOKENS.color.primary,
                }} />
              )}
            </button>
          )
        })}
      </div>
      {onSetDefault && defaultId && (
        <p style={{ marginTop: 7, fontSize: 11, color: TOKENS.color.muted }}>
          {selectedId === defaultId ? (
            <>★ {C.template_is_default}</>
          ) : (
            <button type="button" onClick={() => onSetDefault(selectedId)}
              style={{ color: TOKENS.color.primary, fontWeight: 600, textDecoration: 'underline', textUnderlineOffset: 2 }}>
              {C.template_set_default}
            </button>
          )}
        </p>
      )}
    </div>
  )
}
