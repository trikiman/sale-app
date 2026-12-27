// A1951: stale source snapshots are hidden, never offered as current prices.
import { parseSourceUpdatedAt, getSourceAgeMinutes } from './sourceVisibility'

const COLORS = Object.freeze({ green: 'Зелёные', red: 'Красные', yellow: 'Жёлтые' })
const MOSCOW = new Intl.DateTimeFormat('ru-RU', {
  timeZone: 'Europe/Moscow', day: 'numeric', month: 'long', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
})

export function formatSourceAge(minutes) {
  if (!Number.isFinite(minutes) || minutes < 0) return ''
  if (minutes < 60) return `${Math.ceil(minutes)} мин.`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `${hours} ч.`
  return `${Math.floor(hours / 24)} д. ${hours % 24} ч.`
}

export function formatHiddenSource(color, info, { nowMs = Date.now(), observedAtMs } = {}) {
  const name = COLORS[color]
  if (!name) return ''
  if (info?.status === 'missing' || info?.exists === false) return `${name}: источник недоступен, поэтому скрыты.`
  const timestamp = parseSourceUpdatedAt(info?.updatedAt)
  const age = formatSourceAge(getSourceAgeMinutes(info, { nowMs, observedAtMs }))
  const ageText = age ? ` Возраст данных: ${age}` : ''
  if (timestamp === null || !Number.isFinite(timestamp) || timestamp > nowMs) {
    return `${name}: нет подтверждённого времени обновления, поэтому скрыты.${ageText}`.trim()
  }
  const parts = Object.fromEntries(MOSCOW.formatToParts(timestamp).map(({ type, value }) => [type, value]))
  const when = `${parts.day} ${parts.month}, ${parts.hour}:${parts.minute}`
  return `${name} не обновлялись с ${when} (МСК), поэтому скрыты.${ageText}`.trim()
}

export default function StaleBanner({ dataStale, staleAll, sourceFreshness, staleTypes, nowMs = Date.now(), observedAtMs }) {
  // staleTypes is the same canonical set used to filter products and counters.
  const hidden = Object.keys(COLORS).filter(color => staleTypes?.has(color))
  if (!hidden.length && !dataStale && !staleAll) return null
  const lines = hidden.map(color => formatHiddenSource(color, sourceFreshness?.[color], { nowMs, observedAtMs }))
  const prominent = hidden.length === 3 || !!staleAll
  const classes = prominent
    ? 'stale-banner-prominent anim-scale'
    : 'mt-2 px-4 py-2 rounded-xl bg-yellow-500/20 border border-yellow-500/50 text-yellow-300 text-center text-xs anim-scale'
  return (
    <div className={classes} role="status" aria-live="polite">
      <div className={prominent ? 'stale-banner-prominent-body' : undefined}>
        {lines.length ? lines.map((line, i) => <div key={hidden[i]} className={prominent ? 'stale-banner-prominent-sources' : undefined}>{line}</div>)
          : <div>Свежесть источников не подтверждена.</div>}
      </div>
    </div>
  )
}