import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, render, screen } from '@testing-library/react'
import { NodeMetrics } from '../NodeMetrics'
import { NodeLatency } from '../NodeLatency'
import { useAuthStore } from '@/stores/authStore'
import { api } from '@/api/client'

vi.mock('@/api/client', () => ({ api: { get: vi.fn() } }))

const GIB = 1024 ** 3
const base = {
  kind: 'qemu', status: 'running', uptime_s: 90000, cpu_pct: 7.6, cpu_cores: 4, mem_used: 7.9 * GIB,
  mem_total: 8 * GIB, mem_pct: 98.2, disk_used: 0, disk_total: 32 * GIB, disk_pct: 0, vlan: 30,
  vlan_name: 'Servidores', trunk: false,
}
const answer = (metrics: unknown, ping: unknown = null) =>
  vi.mocked(api.get).mockImplementation(async (url: string) =>
    ({ data: url === '/metrics/latency' ? { nodes: { 'pve-lab-104': { quality: 'boa', avg_ms: 0.3 } } } : { metrics, ping } }))
const liveCalls = () => vi.mocked(api.get).mock.calls.filter(([url]) => url.startsWith('/metrics/live/'))
const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms))

describe('NodeMetrics', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.mocked(api.get).mockReset()
    useAuthStore.setState({ isAuthenticated: true })
  })
  afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks() })

  it('shows VLAN, usage and uptime of a running guest', async () => {
    answer(base)
    render(<NodeMetrics nodeId="pve-lab-104" />)
    await pass(0)
    expect(screen.getByText('VLAN 30 - Servidores')).toBeInTheDocument()
    expect(screen.getByText('98.2%')).toBeInTheDocument()
    expect(screen.getByText('n/d')).toBeInTheDocument() // a VM without guest agent
    expect(screen.getByText('1d 1h 0m 0s')).toBeInTheDocument()
  })

  it('refreshes every second, with one request for the whole panel', async () => {
    answer(base, { ms: 0.42 })
    render(<><NodeMetrics nodeId="pve-lab-104" /><NodeLatency nodeId="pve-lab-104" /></>)
    await pass(0)
    expect(screen.getByText('0.42 ms')).toBeInTheDocument()
    expect(liveCalls()).toHaveLength(1)
    answer({ ...base, cpu_pct: 55.5 })
    await pass(1000)
    expect(screen.getByText('55.5%')).toBeInTheDocument()
    expect(liveCalls()).toHaveLength(2)
  })

  it('follows the selected node and stops when the panel closes', async () => {
    answer(base)
    const panel = (id: string) => <div key={id}><NodeMetrics nodeId={id} /><NodeLatency nodeId={id} /></div>
    const same = (id: string) => <><NodeMetrics nodeId={id} /><NodeLatency nodeId={id} /></>
    const { rerender, unmount } = render(same('pve-a'))
    await pass(0)
    rerender(same('pve-b'))
    expect(screen.queryByTestId('node-metrics')).not.toBeInTheDocument()
    await pass(0)
    expect(liveCalls().at(-1)?.[0]).toBe('/metrics/live/pve-b')
    rerender(panel('pve-c'))
    await pass(1000)
    expect(liveCalls().at(-1)?.[0]).toBe('/metrics/live/pve-c')
    unmount()
    const before = liveCalls().length
    await pass(5000)
    expect(liveCalls()).toHaveLength(before)
  })

  it('does not present reserved memory as usage', async () => {
    answer({ ...base, mem_reserved: true })
    render(<NodeMetrics nodeId="pve-lab-104" />)
    await pass(0)
    expect(screen.queryByText('98.2%')).not.toBeInTheDocument()
    expect(screen.getByText('8.0 GiB reservados')).toBeInTheDocument()
  })

  it('shows only the state of a stopped guest', async () => {
    answer({ ...base, status: 'stopped' })
    render(<NodeMetrics nodeId="pve-lab-103" />)
    await pass(0)
    expect(screen.getByText('stopped')).toBeInTheDocument()
    expect(screen.queryByText('Memoria')).not.toBeInTheDocument()
  })

  it('shows the last backup and the health of the disks', async () => {
    answer({ ...base, status: 'stopped', backup: { text: 'nunca', ok: false }, disks: [{ name: 'SSD (sda)', ok: false, detail: '4 setores pendentes' }] })
    render(<NodeMetrics nodeId="pve-lab-103" />)
    await pass(0)
    expect(screen.getByText('nunca')).toBeInTheDocument()
    expect(screen.getByText('4 setores pendentes')).toBeInTheDocument()
  })

  it('renders nothing for a device outside Proxmox', async () => {
    answer(null, { ms: 0.5 })
    const { container } = render(<NodeMetrics nodeId="fisica-pc" />)
    await pass(0)
    expect(container).toBeEmptyDOMElement()
  })

  it('survives one failure, clears after three, and waits in a hidden tab', async () => {
    answer(base)
    render(<NodeMetrics nodeId="pve-lab-104" />)
    await pass(0)
    vi.mocked(api.get).mockRejectedValue(new Error('502'))
    await pass(1000)
    expect(screen.getByTestId('node-metrics')).toBeInTheDocument()
    await pass(2000)
    expect(screen.queryByTestId('node-metrics')).not.toBeInTheDocument()
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(true)
    const before = liveCalls().length
    await pass(20000)
    expect(liveCalls()).toHaveLength(before)
  })
})
