import { formatMs, QUALITY, useLatency } from '@/stores/latencyStore'
import { useLive } from '@/stores/liveStore'

function Row({ label, value, color }: { label: string; value: string; color?: string }) {
  return (
    <div className="flex justify-between text-xs">
      <span className="text-muted-foreground">{label}</span>
      <span className="font-mono text-foreground" style={color ? { color } : undefined}>{value}</span>
    </div>
  )
}

/** Fork-specific: link quality from the Homelable host to the selected node. */
export function NodeLatency({ nodeId }: { nodeId: string }) {
  const reading = useLatency(nodeId)
  const ping = useLive(nodeId)?.ping
  if (!reading) return null
  const { label, color } = QUALITY[reading.quality]
  return (
    <div className="flex flex-col gap-2 px-4 py-3 border-b border-border" data-testid="node-latency">
      <Row label="Link até o Homelable" value={label} color={color} />
      {reading.quality !== 'local' && (
        <>
          {ping && <Row label="Latência agora" value={ping.ms === null ? 'sem resposta' : formatMs(ping.ms)} />}
          <Row label="Latência média" value={formatMs(reading.avg_ms)} />
          <Row label="Pior resposta" value={formatMs(reading.max_ms)} />
          <Row label="Variação" value={formatMs(reading.jitter_ms)} />
          <Row label="Perda (5 min)" value={`${reading.loss_pct ?? 0}%`} />
        </>
      )}
    </div>
  )
}
