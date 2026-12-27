// Source visibility for current-sale snapshots only (A1951).
// backend/main.py at 72f4054: DEFAULT_STALE_THRESHOLDS_MINUTES = 45 for all three;
// _build_source_freshness returns per-source ageMinutes, staleThresholdMinutes,
// isStale, status, exists and updatedAt. Explicit stale evidence always wins.
const COLORS = Object.freeze(['green', 'red', 'yellow'])
const DEFAULT_THRESHOLD_MINUTES = 45
const number = v => typeof v === 'number' && Number.isFinite(v) && v >= 0
const record = v => !!v && typeof v === 'object' && !Array.isArray(v)
const owns = (obj,key) => Object.prototype.hasOwnProperty.call(obj,key)

// Production timestamp documented by A1951 is UTC. Legacy API emits ISO
// seconds without offset (datetime.fromtimestamp); never use browser-local
// interpretation. Explicit offset is honored; malformed/unknown returns null.
export function parseSourceUpdatedAt(value) {
  if (typeof value !== 'string') return null
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})?$/.exec(value)
  if (!m) return null
  const [,y,mo,d,h,mi,s,,tz] = m
  const year=+y, month=+mo, day=+d
  if (year<1970 || month<1 || month>12 || day<1 ||
      day>new Date(Date.UTC(year,month,0)).getUTCDate() ||
      +h>23 || +mi>59 || +s>59) return null
  if (tz && tz!=='Z' && (+tz.slice(1,3)>23 || +tz.slice(4)>59)) return null
  const ms=Date.parse(tz ? value : value+'Z')
  return Number.isFinite(ms) ? ms : null
}

// The reported age is authoritative at receipt. Store observedAtMs alongside
// the response, not render time: clock ticks then age cached data naturally.
// Older persisted caches without a receipt can use their source timestamp, not
// a merged payload's latest timestamp. Never infer freshness from an invalid age.
export function getSourceAgeMinutes(info,{nowMs=Date.now(),observedAtMs}={}) {
  if (!record(info)) return null
  const age=number(info.ageMinutes) ? info.ageMinutes : null
  if (age!==null && number(nowMs) && number(observedAtMs) && observedAtMs<=nowMs)
    return age+(nowMs-observedAtMs)/60000
  const updated=parseSourceUpdatedAt(info.updatedAt)
  if (number(nowMs) && updated!==null && updated<=nowMs) return (nowMs-updated)/60000
  return age
}

// Partial/legacy absent metadata is backward-compatible: never invent a
// per-color result just because a historic API did not send the map. Supplied
// corrupt evidence is not treated as fresh; explicit staleAll hides all.
export function getStaleTypes(sourceFreshness,{nowMs=Date.now(),observedAtMs,staleAll=false}={}) {
  if (staleAll) return new Set(COLORS)
  const hidden=new Set()
  if (!record(sourceFreshness)) return hidden
  for (const color of COLORS) {
    if (!owns(sourceFreshness,color)) continue
    const info=sourceFreshness[color]
    if (!record(info)) {hidden.add(color);continue}
    if (info.isStale===true || info.exists===false || info.status==='stale' || info.status==='missing') {
      hidden.add(color);continue
    }
    const invalid=(owns(info,'isStale') && typeof info.isStale!=='boolean') ||
      (owns(info,'exists') && typeof info.exists!=='boolean') ||
      (owns(info,'status') && !['ok','stale','missing'].includes(info.status)) ||
      (owns(info,'ageMinutes') && info.ageMinutes!==null && !number(info.ageMinutes)) ||
      (owns(info,'staleThresholdMinutes') && !number(info.staleThresholdMinutes))
    if (invalid) {hidden.add(color);continue}
    const age=getSourceAgeMinutes(info,{nowMs,observedAtMs})
    const threshold=number(info.staleThresholdMinutes) ? info.staleThresholdMinutes : DEFAULT_THRESHOLD_MINUTES
    // Supplied fresh flags without any usable source age are not
    // sufficient to keep a current-sale snapshot visible indefinitely.
    if (age===null || age>threshold) hidden.add(color)
  }
  return hidden
}

export function visibleCatalogProducts(products,staleTypes) {
  if (!Array.isArray(products)) return []
  return products.filter(p => p && !staleTypes?.has(String(p.type || '').toLowerCase()))
}

