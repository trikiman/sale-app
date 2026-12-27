/** How long a discount usually lasts: 45 -> "45 мин", 320 -> "5 ч", 19627 -> "14 дн". */
export function formatSaleWindow(minutes) {
  const m = Math.round(Number(minutes))
  if (!Number.isFinite(m) || m <= 0) return '—'
  if (m < 60) return `${m} мин`
  const hours = Math.round(m / 60)
  return hours < 24 ? `${hours} ч` : `${Math.round(m / 1440)} дн`
}
