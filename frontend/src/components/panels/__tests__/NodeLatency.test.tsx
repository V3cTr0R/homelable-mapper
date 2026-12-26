import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { NodeLatency } from '../NodeLatency'
import { EdgeLatency } from '@/components/canvas/edges/EdgeLatency'
import { useAuthStore } from '@/stores/authStore'
import { api } from '@/api/client'

vi.mock('@/api/client', () => ({ api: { get: vi.fn() } }))

const good = { quality: 'boa', avg_ms: 0.309, max_ms: 0.412, jitter_ms: 0.06, loss_pct: 0 }
const answer = (nodes: Record<string, unknown>) =>
  vi.mocked(api.get).mockImplementation(async (url: string) =>
    ({ data: url === '/metrics/latency' ? { nodes } : { metrics: null, ping: null } }))

describe('latency on the line and in the panel', () => {
  beforeEach(() => {
    vi.mocked(api.get).mockReset()
    useAuthStore.setState({ isAuthenticated: true })
  })

  it('shows value and quality, sharing one request', async () => {
    answer({ zabbix: good })
    render(<><NodeLatency nodeId="zabbix" /><EdgeLatency nodeId="zabbix" x={0} y={0} position="top" /></>)
    expect(await screen.findByText('Boa')).toBeInTheDocument()
    expect(screen.getByTestId('edge-latency')).toHaveTextContent('0.31 ms')
    expect(screen.getByText('0.41 ms')).toBeInTheDocument()
    expect(screen.getByText('0%')).toBeInTheDocument()
    expect(vi.mocked(api.get).mock.calls.filter(([url]) => url === '/metrics/latency')).toHaveLength(1)
  })

  it('names a degraded and a silent link', async () => {
    answer({ a: { ...good, quality: 'ruim', avg_ms: 150 }, b: { quality: 'sem_resposta', avg_ms: null, loss_pct: 100 } })
    render(<><EdgeLatency nodeId="a" x={0} y={0} /><EdgeLatency nodeId="b" x={0} y={0} /></>)
    expect(await screen.findByText(/150 ms · ruim/)).toBeInTheDocument()
    expect(screen.getByText('sem resposta')).toBeInTheDocument()
  })

  it('marks the measuring host and leaves its line clean', async () => {
    answer({ homelable: { quality: 'local' } })
    render(<><NodeLatency nodeId="homelable" /><EdgeLatency nodeId="homelable" x={0} y={0} /></>)
    expect(await screen.findByText('Origem da medição')).toBeInTheDocument()
    expect(screen.queryByTestId('edge-latency')).not.toBeInTheDocument()
  })

  it('never asks without a session and drops old readings on failure', async () => {
    useAuthStore.setState({ isAuthenticated: false })
    const { unmount } = render(<NodeLatency nodeId="zabbix" />)
    expect(api.get).not.toHaveBeenCalled()
    unmount()
    useAuthStore.setState({ isAuthenticated: true })
    vi.mocked(api.get).mockRejectedValue(new Error('502'))
    render(<NodeLatency nodeId="homelable" />)
    await waitFor(() => expect(screen.queryByTestId('node-latency')).not.toBeInTheDocument())
  })
})
