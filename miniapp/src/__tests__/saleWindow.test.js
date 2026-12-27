import { describe, it, expect } from 'vitest'
import { formatSaleWindow } from '../saleWindow'

describe('formatSaleWindow', () => {
  it.each([[45, '45 мин'], [59.6, '1 ч'], [320, '5 ч'], [1439, '1 дн'], [1440, '1 дн'], [19627, '14 дн'], [180125, '125 дн']])('%s', (m, text) => {
    expect(formatSaleWindow(m)).toBe(text)
  })
  it.each([0, -5, null, undefined, 'x'])('no data: %s', (m) => expect(formatSaleWindow(m)).toBe('—'))
})
