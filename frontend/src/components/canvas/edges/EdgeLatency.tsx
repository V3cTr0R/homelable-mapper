import { formatMs, QUALITY, useLatency } from '@/stores/latencyStore'

interface EdgeLatencyProps {
  nodeId: string
  x: number
  y: number
  position?: string
  opacity?: string | number
}

/** Fork-specific: latency tag where a line reaches its device. It sits at the
 *  end, not the middle, because the lines of one host overlap near the host. */
export function EdgeLatency({ nodeId, x, y, position, opacity }: EdgeLatencyProps) {
  const reading = useLatency(nodeId)
  if (!reading || reading.quality === 'local') return null
  const { label, color } = QUALITY[reading.quality]
  const dx = position === 'left' ? -36 : position === 'right' ? 36 : 0
  const dy = position === 'top' ? -16 : position === 'bottom' ? 16 : 0
  return (
    <div
      data-testid="edge-latency"
      className="absolute pointer-events-none font-mono text-[10px] leading-none px-1.5 py-1 rounded bg-popover text-foreground flex items-center gap-1 whitespace-nowrap"
      style={{
        transform: `translate(-50%, -50%) translate(${x + dx}px, ${y + dy}px)`,
        border: `1px solid ${color}`,
        opacity,
        transition: 'opacity 0.15s',
      }}
    >
      <span className="h-1.5 w-1.5 rounded-full" style={{ backgroundColor: color }} />
      {reading.quality === 'sem_resposta' ? 'sem resposta' : formatMs(reading.avg_ms)}
      {reading.quality === 'regular' || reading.quality === 'ruim' ? ` · ${label.toLowerCase()}` : ''}
    </div>
  )
}
