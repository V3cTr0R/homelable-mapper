import { useEffect, useState, type KeyboardEvent, type PointerEvent, type ReactNode } from 'react'
import { ChevronsLeft, ChevronsRight } from 'lucide-react'

/** Fork-specific: the right-hand detail panel, with a width the user can drag. */

const STORAGE_KEY = 'homelable.detailPanelWidth'
export const MIN_WIDTH = 288 // the original w-72
const WIDE_WIDTH = 520
const KEY_STEP = 24

/** Never let the panel swallow the canvas, whatever the window size. */
const maxWidth = () => Math.max(MIN_WIDTH, Math.round(window.innerWidth * 0.6))
const clamp = (w: number) => Math.min(Math.max(Math.round(w), MIN_WIDTH), maxWidth())

function storedWidth(): number {
  try {
    const saved = Number(localStorage.getItem(STORAGE_KEY))
    return saved > 0 ? clamp(saved) : MIN_WIDTH
  } catch {
    return MIN_WIDTH
  }
}

export function ResizablePanel({ children }: { children: ReactNode }) {
  const [width, setWidth] = useState(storedWidth)
  const [dragging, setDragging] = useState(false)
  const expanded = width > MIN_WIDTH

  useEffect(() => {
    if (dragging) return // one write per drag, not one per pixel
    try {
      localStorage.setItem(STORAGE_KEY, String(width))
    } catch {
      // private mode: the width just lasts for this visit
    }
  }, [width, dragging])

  useEffect(() => {
    const onResize = () => setWidth((w) => clamp(w))
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  const onPointerDown = (e: PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return
    e.preventDefault()
    e.currentTarget.setPointerCapture?.(e.pointerId)
    setDragging(true)
  }
  // The panel is flush with the window's right edge, so its width is the distance to it.
  const onPointerMove = (e: PointerEvent<HTMLDivElement>) => {
    if (dragging) setWidth(clamp(window.innerWidth - e.clientX))
  }
  const stop = () => setDragging(false)

  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return
    e.preventDefault()
    e.stopPropagation() // arrows also nudge the selected node on the canvas
    setWidth((w) => clamp(w + (e.key === 'ArrowLeft' ? KEY_STEP : -KEY_STEP)))
  }

  return (
    <div className="relative shrink-0 flex min-h-0" style={{ width }} data-testid="resizable-panel">
      <div
        role="separator"
        aria-orientation="vertical"
        aria-label="Largura do painel"
        aria-valuenow={width}
        aria-valuemin={MIN_WIDTH}
        aria-valuemax={maxWidth()}
        tabIndex={0}
        title="Arraste para alargar"
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={stop}
        onPointerCancel={stop}
        onLostPointerCapture={stop}
        onKeyDown={onKeyDown}
        className={`absolute left-0 top-0 h-full w-1.5 z-10 cursor-col-resize touch-none transition-colors hover:bg-primary/60 focus-visible:bg-primary/60 outline-none ${dragging ? 'bg-primary/60' : ''}`}
      />
      <button
        type="button"
        aria-label={expanded ? 'Recolher painel' : 'Expandir painel'}
        title={expanded ? 'Recolher painel' : 'Expandir painel'}
        onClick={() => setWidth(expanded ? MIN_WIDTH : clamp(WIDE_WIDTH))}
        className="absolute -left-6 top-3 z-10 flex h-6 w-6 items-center justify-center rounded-l border border-r-0 border-border bg-popover text-muted-foreground hover:text-foreground cursor-pointer"
      >
        {expanded ? <ChevronsRight size={14} /> : <ChevronsLeft size={14} />}
      </button>
      <aside className="w-full min-w-0 flex flex-col border-l border-border bg-popover overflow-y-auto">
        {children}
      </aside>
    </div>
  )
}
