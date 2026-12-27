// A1951 replaces the old "preserved prices" copy contract.
import { describe, it, expect } from 'vitest'
import { render } from '@testing-library/react'
import StaleBanner, {formatSourceAge, formatHiddenSource} from '../StaleBanner'

const nowMs = Date.parse('2026-12-27T16:47:30Z')
const source = {green:{updatedAt:'2026-12-25T20:54:30Z',ageMinutes:2633,isStale:true},
  red:{updatedAt:'2026-12-27T16:34:30+00:00',ageMinutes:13,isStale:true},
  yellow:{status:'missing',exists:false,isStale:true}}
const types=(...colors)=>new Set(colors)

describe('A1951 StaleBanner', () => {
  it('renders nothing when fresh even when empty', () => {
    const {container}=render(<StaleBanner staleTypes={types()} sourceFreshness={{}} />)
    expect(container.firstChild).toBeNull()
  })
  it('renders one explicit hidden-color line independently of aggregate stale flag', () => {
    const {container}=render(<StaleBanner staleTypes={types('green')} sourceFreshness={source} nowMs={nowMs} />)
    const b=container.firstChild
    expect(b).toHaveAttribute('role','status')
    expect(b).toHaveAttribute('aria-live','polite')
    expect(b).toHaveTextContent('Зелёные не обновлялись с 25 декабря, 23:54 (МСК), поэтому скрыты')
    expect(b).toHaveTextContent('1 д. 19 ч.')
    expect(b).not.toHaveTextContent('Красные')
    expect(b).not.toHaveTextContent('2633 мин')
    expect(b.className).toMatch(/bg-yellow-500/)
  })
  it('shows all three separately and no recovery promise/cached prices', () => {
    const {container}=render(<StaleBanner staleAll={{estimatedRecoveryS:180}} staleTypes={types('green','red','yellow')} sourceFreshness={source} nowMs={nowMs} />)
    const b=container.firstChild
    expect(b).toHaveClass('stale-banner-prominent')
    expect(b.querySelectorAll('.stale-banner-prominent-sources')).toHaveLength(3)
    expect(b).toHaveTextContent('Красные не обновлялись с 27 декабря, 19:34 (МСК)')
    expect(b).toHaveTextContent('Жёлтые: источник недоступен, поэтому скрыты')
    expect(b).not.toHaveTextContent(/последние известные цены|через ~|0 товаров/i)
  })
  it('does not claim unknown aggregate implies hiding a known type', () => {
    const {container}=render(<StaleBanner dataStale staleTypes={types()} />)
    expect(container.firstChild).toHaveTextContent('Свежесть источников не подтверждена')
    expect(container.firstChild).not.toHaveTextContent('скрыты')
  })
  it('uses honest invalid/future and missing date fallback', () => {
    expect(formatHiddenSource('green',{updatedAt:'invalid'}, {nowMs})).toContain('нет подтверждённого времени обновления')
    expect(formatHiddenSource('red',{updatedAt:'2027-01-01T00:00:00Z'},{nowMs})).toContain('нет подтверждённого времени обновления')
    expect(formatHiddenSource('yellow',{exists:false},{nowMs})).toContain('источник недоступен')
  })
  it('uses readable finite age, not minute numbers for hours/days', () => {
    expect(formatSourceAge(5.4)).toBe('6 мин.')
    expect(formatSourceAge(60)).toBe('1 ч.')
    expect(formatSourceAge(1440)).toBe('1 д. 0 ч.')
    expect(formatSourceAge(2633)).toBe('1 д. 19 ч.')
    expect(formatSourceAge(NaN)).toBe('')
    expect(formatSourceAge(-1)).toBe('')
  })
})

it('matches observed public response naive UTC source, no stale count or fake ETA', () => {
  const actualNow=Date.parse('2026-12-27T16:58:24Z')
  const observed={updatedAt:'2026-12-25T20:54:30',ageMinutes:2643.9,staleThresholdMinutes:45,status:'stale',isStale:true}
  const {container}=render(<StaleBanner staleTypes={types('green')} sourceFreshness={{green:observed}} nowMs={actualNow} observedAtMs={actualNow}/>)
  expect(container.firstChild).toHaveTextContent('Зелёные не обновлялись с 25 декабря, 23:54 (МСК), поэтому скрыты')
  expect(container.firstChild).toHaveTextContent('1 д. 20 ч.')
  expect(container.firstChild).not.toHaveTextContent(/30 товаров|2643\.9 мин|через ~/)
})
