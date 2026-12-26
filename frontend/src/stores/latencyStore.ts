import { useEffect } from 'react'
import { create } from 'zustand'
import { api } from '@/api/client'
import { useAuthStore } from '@/stores/authStore'

/** Fork-specific: latency from the Homelable host to each canvas node. */
export interface Latency {
  quality: 'boa' | 'regular' | 'ruim' | 'sem_resposta' | 'local'
  avg_ms?: number | null
  max_ms?: number | null
  jitter_ms?: number | null
  loss_pct?: number
}

export const QUALITY: Record<Latency['quality'], { label: string; color: string }> = {
  boa: { label: 'Boa', color: '#22c55e' },
  regular: { label: 'Regular', color: '#f59e0b' },
  ruim: { label: 'Ruim', color: '#ef4444' },
  sem_resposta: { label: 'Sem resposta', color: '#f59e0b' },
  local: { label: 'Origem da medição', color: '#94a3b8' },
}

export const formatMs = (ms: number | null | undefined) =>
  ms == null ? 'n/d' : `${ms < 10 ? ms.toFixed(2) : ms.toFixed(0)} ms`

const REFRESH_MS = 5_000

const useStore = create<{ nodes: Record<string, Latency> }>(() => ({ nodes: {} }))
let watchers = 0
let timer: ReturnType<typeof setInterval> | undefined

async function load() {
  try {
    const res = await api.get<{ nodes: Record<string, Latency> }>('/metrics/latency')
    useStore.setState({ nodes: res.data.nodes })
  } catch {
    useStore.setState({ nodes: {} }) // no reading is better than an old one
  }
}

/** One node's reading. Every line and panel on screen shares a single poll. */
export function useLatency(nodeId: string): Latency | undefined {
  // The public live view has no session: asking there would only earn a 401.
  const signedIn = useAuthStore((s) => s.isAuthenticated)
  useEffect(() => {
    if (!signedIn) return
    if (++watchers === 1) {
      void load()
      timer = setInterval(load, REFRESH_MS)
    }
    return () => {
      if (--watchers === 0) clearInterval(timer)
    }
  }, [signedIn])
  return useStore((s) => (signedIn ? s.nodes[nodeId] : undefined))
}
