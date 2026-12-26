import { useLive } from '@/stores/liveStore'

const GIB = 1024 ** 3

const barColor = (pct: number) => (pct >= 90 ? '#ef4444' : pct >= 75 ? '#f59e0b' : '#22c55e')

function formatUptime(s: number | null): string {
  if (!s) return '-'
  const d = Math.floor(s / 86400)
  const h = Math.floor((s % 86400) / 3600)
  const m = Math.floor((s % 3600) / 60)
  const hms = `${h}h ${m}m ${Math.floor(s % 60)}s`
  return d > 0 ? `${d}d ${hms}` : hms
}

function Bar({ label, pct, detail }: { label: string; pct: number | null; detail?: string }) {
  const value = pct ?? 0
  return (
    <div className="flex flex-col gap-1">
      <div className="flex justify-between text-xs">
        <span className="text-muted-foreground">{label}</span>
        <span className="font-mono text-foreground">
          {pct === null ? 'n/d' : `${value.toFixed(1)}%`}
          {detail ? <span className="text-muted-foreground"> {detail}</span> : null}
        </span>
      </div>
      <div className="h-1.5 w-full rounded bg-border overflow-hidden">
        <div className="h-full rounded transition-all" style={{ width: `${Math.min(value, 100)}%`, backgroundColor: barColor(value) }} />
      </div>
    </div>
  )
}

/** Live CPU / RAM / disk / VLAN for a Proxmox-backed node. Renders nothing for other nodes. */
export function NodeMetrics({ nodeId }: { nodeId: string }) {
  const m = useLive(nodeId)?.metrics
  if (!m) return null

  const isGuest = m.kind !== 'node'
  const memDetail = m.mem_total && m.mem_reserved ? `${(m.mem_total / GIB).toFixed(1)} GiB reservados` : m.mem_total ? `${((m.mem_used ?? 0) / GIB).toFixed(1)}/${(m.mem_total / GIB).toFixed(1)} GiB` : undefined
  const diskDetail = m.disk_total && m.disk_used ? `${((m.disk_used ?? 0) / GIB).toFixed(0)}/${(m.disk_total / GIB).toFixed(0)} GiB` : undefined
  const vlanLabel = m.trunk ? m.vlan_name : m.vlan !== null ? `VLAN ${m.vlan} - ${m.vlan_name}` : m.vlan_name

  return (
    <div className="flex flex-col gap-3 px-4 py-3 border-b border-border" data-testid="node-metrics">
      <div className="flex justify-between text-xs">
        <span className="text-muted-foreground">Rede</span>
        <span className="font-mono text-primary">{vlanLabel}</span>
      </div>
      {m.status === 'running' || m.status === 'online' ? (
        <>
          <Bar label={`CPU${m.cpu_cores ? ` (${m.cpu_cores} vCPU)` : ''}`} pct={m.cpu_pct} />
          <Bar label="Memoria" pct={m.mem_reserved ? null : m.mem_pct} detail={memDetail} />
          <Bar label="Disco" pct={isGuest && m.kind === 'qemu' && !m.disk_used ? null : m.disk_pct} detail={diskDetail} />
          <div className="flex justify-between text-xs">
            <span className="text-muted-foreground flex items-center gap-1.5">
              Uptime
              <span className="flex items-center gap-1 text-[10px] text-[#22c55e]">
                <span className="h-1.5 w-1.5 rounded-full bg-[#22c55e] animate-pulse" />ao vivo
              </span>
            </span>
            <span className="font-mono text-foreground">{formatUptime(m.uptime_s)}</span>
          </div>
        </>
      ) : (
        <div className="text-xs text-muted-foreground">Estado no Proxmox: <span className="font-mono text-foreground">{m.status}</span></div>
      )}
      {m.backup && (
        <div className="flex justify-between text-xs">
          <span className="text-muted-foreground">Último backup</span>
          <span className="font-mono" style={{ color: m.backup.ok ? '#22c55e' : '#ef4444' }}>{m.backup.text}</span>
        </div>
      )}
      {m.disks?.map((d) => (
        <div key={d.name} className="flex flex-col text-xs">
          <span className="text-foreground">{d.name}</span>
          <span style={{ color: d.ok ? '#22c55e' : '#f59e0b' }}>{d.detail}</span>
        </div>
      ))}
    </div>
  )
}
