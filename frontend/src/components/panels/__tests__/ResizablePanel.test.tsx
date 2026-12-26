import { describe, it, expect, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { ResizablePanel, MIN_WIDTH } from '../ResizablePanel'

const KEY = 'homelable.detailPanelWidth'
const width = () => screen.getByTestId('resizable-panel').style.width
const show = () => render(<ResizablePanel>conteudo</ResizablePanel>)

describe('ResizablePanel', () => {
  beforeEach(() => {
    localStorage.removeItem(KEY)
    window.innerWidth = 1500
  })

  it('starts at the original width', () => {
    show()
    expect(width()).toBe(`${MIN_WIDTH}px`)
    expect(screen.getByText('conteudo')).toBeInTheDocument()
  })

  it('follows the drag and remembers the width', () => {
    const { unmount } = show()
    const handle = screen.getByRole('separator')
    fireEvent.pointerDown(handle, { button: 0, clientX: 1212 })
    fireEvent.pointerMove(handle, { clientX: 900 })
    expect(width()).toBe('600px')
    fireEvent.pointerUp(handle)
    fireEvent.pointerMove(handle, { clientX: 700 })
    expect(width()).toBe('600px')
    unmount()
    show()
    expect(width()).toBe('600px')
  })

  it('stays between the original width and 60% of the window', () => {
    show()
    const handle = screen.getByRole('separator')
    fireEvent.pointerDown(handle, { button: 0 })
    fireEvent.pointerMove(handle, { clientX: 10 })
    expect(width()).toBe('900px')
    fireEvent.pointerMove(handle, { clientX: 1490 })
    expect(width()).toBe(`${MIN_WIDTH}px`)
  })

  it('toggles with the button and nudges with the keyboard', () => {
    show()
    fireEvent.click(screen.getByRole('button', { name: 'Expandir painel' }))
    expect(width()).toBe('520px')
    fireEvent.keyDown(screen.getByRole('separator'), { key: 'ArrowLeft' })
    expect(width()).toBe('544px')
    fireEvent.click(screen.getByRole('button', { name: 'Recolher painel' }))
    expect(width()).toBe(`${MIN_WIDTH}px`)
  })

  it('ignores a broken stored value', () => {
    localStorage.setItem(KEY, 'abc')
    show()
    expect(width()).toBe(`${MIN_WIDTH}px`)
  })
})
