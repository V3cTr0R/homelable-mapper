import { useEffect } from 'react'
import { create } from 'zustand'
import { api } from '@/api/client'
import { useAuthStore } from '@/stores/authStore'

/** Fork-specific: current reading of the node open in the side panel. */
export interface LiveMetrics {
  kind: string
  status: string
  uptime_s: number | null
  cpu_pct: number
  cpu_cores: number | null
  mem_used: number | null
  mem_total: number | null
  mem_pct: number | null
  /** The guest does not report its memory: these are the host's numbers. */
  mem_reserved?: boolean
  disk_used: number | null
  disk_total: number | null
  disk_pct: number | null
  vlan: number | null
  vlan_name: string
  trunk: boolean
  /** Last good backup of a guest. */
  backup?: { text: string; ok: boolean }
  /** SMART health of the disks of a Proxmox host. */
  disks?: { name: string; ok: boolean; detail: string }[]
}

export interface Live {
  metrics: LiveMetrics | null
  ping: { ms: number | null } | null
}

const REFRESH_MS = 1_000
const RETRY_MS = 5_000
/** One lost answer must not blank the panel; a real outage must. */
const FAILURES_BEFORE_CLEAR = 3

const useStore = create<{ nodeId: string | null; data: Live | null }>(() => ({ nodeId: null, data: null }))
let watchers = 0
let stop: (() => void) | undefined

function watch(nodeId: string): () => void {
  let alive = true
  let failures = 0
  let timer: ReturnType<typeof setTimeout> | undefined
  const tick = async () => {
    // A background tab asks for nothing, and catches up when it is shown again.
    if (!document.hidden) {
      try {
        const res = await api.get<Live>(`/metrics/live/${encodeURIComponent(nodeId)}`)
        if (alive) useStore.setState({ nodeId, data: res.data })
        failures = 0
      } catch {
        if (alive && ++failures >= FAILURES_BEFORE_CLEAR) useStore.setState({ nodeId, data: null })
      }
    }
    // Next request only after this one ended: a slow server is never flooded.
    if (alive) timer = setTimeout(tick, failures >= FAILURES_BEFORE_CLEAR ? RETRY_MS : REFRESH_MS)
  }
  void tick()
  return () => { alive = false; clearTimeout(timer) }
}

/** The panel's parts share one poll: only one node is open at a time. */
export function useLive(nodeId: string): Live | null {
  const signedIn = useAuthStore((s) => s.isAuthenticated)
  useEffect(() => {
    if (!signedIn) return
    if (++watchers === 1) stop = watch(nodeId)
    return () => {
      if (--watchers === 0) stop?.()
    }
  }, [signedIn, nodeId])
  return useStore((s) => (signedIn && s.nodeId === nodeId ? s.data : null))
}
