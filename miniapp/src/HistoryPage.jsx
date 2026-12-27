import { useState, useEffect, useCallback, useRef, useMemo, memo } from 'react'

import { getAuthHeaders } from './api'
import { formatSaleWindow } from './saleWindow'
import { getHistorySearchState } from './historySearchState'

const API_BASE = '/api'
const EMPTY_STALE = new Set()

// Category emoji map (shared with App.jsx)
const CATEGORY_EMOJI = {
  'Хлеб, хлебные изделия': '🥖', 'Хлеб и выпечка': '🥖',
  'Молоко, молочные продукты': '🥛', 'Молочные продукты': '🥛',
  'Овощи, фрукты, ягоды, зелень': '🥬', 'Овощи и фрукты': '🥬',
  'Мясо, птица': '🥩', 'Рыба, икра и морепродукты': '🐟',
  'Готовая еда': '🍱', 'Сладости и десерты': '🍰',
  'Напитки': '🥤', 'Сыры': '🧀',
  'Замороженные продукты': '🧊', 'Масло, соусы, специи': '🫒',
  'Консервация': '🥫', 'Снеки и орехи': '🥜',
  'Особое питание': '🌿', 'Чай и кофе': '☕',
  'Товары для дома и кухни': '🏠', 'Товары для детей': '👶',
  'Кафе': '☕', 'Новинки': '✨',
}
const getCategoryEmoji = (c) => CATEGORY_EMOJI[c] || '📦'

const TYPE_COLORS = {
  green: { bg: 'rgba(34, 197, 94, 0.08)', border: 'rgba(34, 197, 94, 0.25)', text: '#4ade80', dot: '#22c55e', badge: 'rgba(34, 197, 94, 0.9)' },
  red: { bg: 'rgba(239, 68, 68, 0.08)', border: 'rgba(239, 68, 68, 0.25)', text: '#f87171', dot: '#ef4444', badge: 'rgba(239, 68, 68, 0.9)' },
  yellow: { bg: 'rgba(234, 179, 8, 0.08)', border: 'rgba(234, 179, 8, 0.25)', text: '#fbbf24', dot: '#eab308', badge: 'rgba(234, 179, 8, 0.9)' },
}

const DAY_LABELS = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс']

// 7-day mini timeline bar
function MiniTimeline({ dayPattern, saleType }) {
  if (!dayPattern || !Object.keys(dayPattern).length) return null
  const color = TYPE_COLORS[saleType] || TYPE_COLORS.green
  return (
    <div className="hcard-timeline">
      <div className="hcard-timeline-label">Частота по дням недели</div>
      <div className="hcard-timeline-row">
        {DAY_LABELS.map((day, i) => {
          const prob = dayPattern ? (dayPattern[String(i)] || 0) : 0
          const hasData = prob > 0
          return (
            <div key={i} className="hcard-timeline-col">
              <div className="hcard-timeline-day">{day}</div>
              <div
                className={`hcard-timeline-bar ${hasData ? '' : 'empty'}`}
                // eslint-disable-next-line react/forbid-dom-props -- TODO(v1.27): timeline bar background + opacity are data-driven (color.dot + prob); refactor via CSS custom properties (--bar-color, --bar-alpha)
                style={hasData ? { background: color.dot, opacity: 0.3 + prob * 0.7 } : {}}
              />
            </div>
          )
        })}
      </div>
    </div>
  )
}

// Confidence dots
function ConfidenceDots({ level }) {
  const colors = level === 'high' ? ['#22c55e', '#22c55e', '#22c55e'] :
    level === 'medium' ? ['#eab308', '#eab308', 'rgba(255,255,255,0.15)'] :
      ['#ef4444', 'rgba(255,255,255,0.15)', 'rgba(255,255,255,0.15)']
  return (
    <span className="hcard-dots">
      {colors.map((c, i) => (
        // eslint-disable-next-line react/forbid-dom-props -- TODO(v1.27): per-instance sparkline dot color is dynamic; refactor via CSS custom properties (--hcard-dot-color)
        <span key={i} className="hcard-dot" style={{ background: c }} />
      ))}
    </span>
  )
}

// History card — vertical layout matching mockup
const HistoryCard = memo(function HistoryCard({ product, onClick, isFavorite, onToggleFavorite, searchActive }) {
  // v1.22 UX-BUG-01: prefer live sale type (from today's proposals.json) over
  // historical last_sale_type. Live search results should render with their
  // CURRENT badge color, matching the main page. Falls back to last_sale_type
  // for history-only rows, then 'green' as final default.
  const type = product.currentSaleType || product.last_sale_type || 'green'
  const tc = TYPE_COLORS[type] || TYPE_COLORS.green
  const hasSales = product.total_sale_count > 0
  const isGhost = !hasSales && !product.is_currently_on_sale
  const staleCurrent = product.staleCurrent === true
  const searchState = staleCurrent
    ? { kind: 'history', label: 'Архивная запись', detail: 'Актуальность скидки не подтверждена' }
    : searchActive ? getHistorySearchState(product) : null

  const handleFavClick = (e) => {
    e.stopPropagation()
    if (onToggleFavorite) onToggleFavorite(product)
  }

  return (
    <div
      className={`hcard ${isGhost ? 'hcard-ghost' : ''} anim-fade`}
      onClick={() => onClick(product)}
      // eslint-disable-next-line react/forbid-dom-props -- TODO(v1.27): per-card theme tint is dynamic from TYPE_COLORS; refactor via CSS custom properties driven by data-attr (data-type) on the card
      style={{ cursor: 'pointer', transition: 'transform 0.2s, box-shadow 0.2s', ...(hasSales && !staleCurrent ? { background: tc.bg, borderColor: tc.border } : {}) }}
    >
      {/* Image section */}
      <div className="hcard-image-wrap">
        {product.image_url ? (
          <img
            src={product.image_url}
            alt=""
            className="hcard-img"
            loading="lazy"
            referrerPolicy="no-referrer"
          />
        ) : (
          <div className="hcard-img-placeholder">📦</div>
        )}

        {/* Type badge — top left */}
        {hasSales && !staleCurrent && product.avg_discount_pct > 0 && (
          // eslint-disable-next-line react/forbid-dom-props -- TODO(v1.27): badge color is dynamic per-type from TYPE_COLORS; refactor via data-type attr + CSS custom property
          <span className="hcard-type-badge" style={{ background: tc.badge }}>
            {type === 'green' ? 'Зелёные' : type === 'red' ? 'Красные' : 'Жёлтые'} {Math.round(product.avg_discount_pct)}%
          </span>
        )}

        {/* Favorite heart — top right */}
        <button
          className={`hcard-fav-btn ${isFavorite ? 'active' : ''}`}
          onClick={handleFavClick}
          aria-label={isFavorite ? 'Remove from favorites' : 'Add to favorites'}
        >
          {isFavorite ? '❤️' : '🤍'}
        </button>

        {/* Live indicator */}
        {product.is_currently_on_sale && (
          // eslint-disable-next-line react/forbid-dom-props -- TODO(v1.27): live-dot top offset shifts to clear the favorite heart when active; refactor via state class (.hcard-live-dot--with-fav)
          <span className="hcard-live-dot" style={isFavorite ? { top: 36 } : {}}>●</span>
        )}
      </div>

      {/* Info section */}
      <div className="hcard-body">
        <div className="hcard-name">{product.name}</div>
        {searchState && (
          <div className="hcard-state-row">
            <span className={`hcard-state-chip hcard-state-chip-${searchState.kind}`}>
              {searchState.label}
            </span>
            <div className="hcard-state-detail">{searchState.detail}</div>
          </div>
        )}

        {staleCurrent ? (
          <div className="hcard-no-data">
            <span>История: {product.last_sale_at ? String(product.last_sale_at).slice(0, 10) : 'дата не указана'}</span>
          </div>
        ) : hasSales ? (
          <>
            {/* Price row */}
            <div className="hcard-price-row">
              {/* eslint-disable-next-line react/forbid-dom-props -- TODO(v1.27): price text color is dynamic per-type from TYPE_COLORS; refactor via data-type attr + CSS custom property */}
              <span className="hcard-price" style={{ color: tc.text }}>
                {product.last_known_price > 0 ? `${product.last_known_price} ₽` : ''}
              </span>
              {product.last_old_price > 0 && (
                <span className="hcard-old-price">{product.last_old_price} ₽</span>
              )}
            </div>

            {/* Stats */}
            <div className="hcard-stats">
              <span>🔥 {product.total_sale_count}×</span>
              {product.avg_window_min > 0 && (
                <span>⏱ {formatSaleWindow(product.avg_window_min)}</span>
              )}
            </div>

            {/* 7-day mini timeline */}
            <MiniTimeline dayPattern={product.day_pattern} saleType={type} />

            {/* Prediction */}
            {product.usual_time && (
              <div className="hcard-prediction">
                <span>🔮 обычно ~{product.usual_time}</span>
                <ConfidenceDots level={product.confidence || 'low'} />
              </div>
            )}
          </>
        ) : (
          <div className="hcard-no-data">
            <span className="u-opacity-50">
              {searchState?.kind === 'catalog' ? '📦 Скидок пока не было' : '📊 Нет данных'}
            </span>
          </div>
        )}
      </div>
    </div>
  )
}, (prev, next) =>
  prev.product === next.product &&
  prev.isFavorite === next.isFavorite &&
  prev.searchActive === next.searchActive &&
  prev.onClick === next.onClick &&
  prev.onToggleFavorite === next.onToggleFavorite
)

// Filter chips — type filters are multi-selectable, special filters are exclusive
function productNoun(count) {
  const last = count % 10, lastTwo = count % 100
  if (lastTwo >= 11 && lastTwo <= 14) return 'товаров'
  if (last === 1) return 'товар'
  return last >= 2 && last <= 4 ? 'товара' : 'товаров'
}

const TYPE_FILTERS = ['green', 'red', 'yellow']
const FILTERS = [
  { id: 'all', label: '🔍 Все', color: null },
  { id: 'green', label: '🟢 Зелёные', color: '#22c55e' },
  { id: 'red', label: '🔴 Красные', color: '#ef4444' },
  { id: 'yellow', label: '🟡 Жёлтые', color: '#eab308' },
  { id: 'favorites', label: '⭐ Избранное', color: '#f97316' },
  { id: 'predicted_soon', label: '🔮 Скоро', color: '#818cf8' },
]

const SORTS = [
  { id: 'last_seen', label: 'Недавние' },
  { id: 'most_frequent', label: 'Частые' },
  { id: 'alphabetical', label: 'А-Я' },
]

export default function HistoryPage({ onBack, onOpenDetail, favorites = new Set(), onToggleFavorite, userId: _userId, historyState, staleTypes = EMPTY_STALE, staleCurrentIds = EMPTY_STALE }) {
  const restore = useRef(historyState?.current || null)
  const restoring = useRef(Boolean(restore.current))
  const [loadError, setLoadError] = useState(null)
  const [retry, setRetry] = useState(0)
  const generation = useRef(0)
  const activeRequest = useRef(null)
  const [loadedGroupScope, setLoadedGroupScope] = useState(null)
  const [groupError, setGroupError] = useState(false)
  const [groupRetry, setGroupRetry] = useState(0)
  const [products, setProducts] = useState([])
  const [loading, setLoading] = useState(true)
  const [loadingMore, setLoadingMore] = useState(false)
  const [searchInput, setSearchInput] = useState(restore.current?.searchInput || '')
  const [search, setSearch] = useState(restore.current?.search || '')
  // Multi-select: Set of active type filters; empty = all. Special filters stored separately.
  const [activeTypes, setActiveTypes] = useState(new Set(restore.current?.activeTypes || []))
  const [specialFilter, setSpecialFilter] = useState(restore.current?.specialFilter || null) // 'favorites' | 'predicted_soon' | null
  const [sort, setSort] = useState(restore.current?.sort || 'last_seen')
  const [page, setPage] = useState(1)
  const [totalPages, setTotalPages] = useState(0)
  const [total, setTotal] = useState(0)
  const searchTimeout = useRef(null)
  const wasSearchActiveRef = useRef(Boolean(restore.current?.search))
  const listRef = useRef(null)

  // v1.7: Group/subgroup drill-down
  const [allGroups, setAllGroups] = useState([]) // from /api/groups
  const [selectedGroup, setSelectedGroup] = useState(restore.current?.selectedGroup || null)
  const [selectedSubgroup, setSelectedSubgroup] = useState(restore.current?.selectedSubgroup || null)

  // Derived filter state for API
  const filterParam = specialFilter === 'predicted_soon'
    ? 'predicted_soon'
    : activeTypes.size > 0
      ? [...activeTypes].join(',')
      : null

  // For client-side favorites filtering
  const isClientFilter = specialFilter === 'favorites'
  const groupsScope = search ? 'all' : 'history'

  useEffect(() => {
    const isSearchActive = Boolean(search)
    if (wasSearchActiveRef.current === isSearchActive) return
    wasSearchActiveRef.current = isSearchActive
    setSelectedGroup(null)
    setSelectedSubgroup(null)
  }, [search])

  // Handle chip clicks: type filters toggle, special filters are exclusive
  const handleFilterClick = (id) => {
    if (id === 'all') {
      setActiveTypes(new Set())
      setSpecialFilter(null)
    } else if (TYPE_FILTERS.includes(id)) {
      setSpecialFilter(null)
      setActiveTypes(prev => {
        const next = new Set(prev)
        if (next.has(id)) {
          next.delete(id)
        } else {
          next.add(id)
        }
        return next
      })
    } else {
      // Special filters (favorites, predicted_soon) — exclusive
      setActiveTypes(new Set())
      setSpecialFilter(prev => prev === id ? null : id)
    }
  }

  // Check if a chip is active
  const isChipActive = (id) => {
    if (id === 'all') return activeTypes.size === 0 && !specialFilter
    if (TYPE_FILTERS.includes(id)) return activeTypes.has(id)
    return specialFilter === id
  }

  // Check if any filter is active (for reset button)
  const hasActiveFilter = activeTypes.size > 0 || specialFilter !== null || selectedGroup !== null || selectedSubgroup !== null

  const fetchProducts = useCallback(async (pageNum, append, req, restorePage = 1) => {
    if (!req || req !== activeRequest.current || req.pending || (append && pageNum <= (req.lastPage || 0))) return
    req.pending = true
    if (req.controller.signal.aborted) req.controller = new AbortController()
    const deadline = Date.now() + 45000
    if (append) setLoadingMore(true)
    else { setLoading(true); setLoadError(null) }
    const current = () => req === activeRequest.current
    const loadPage = async n => {
      let timer
      try {
        return await Promise.race([(async () => {
      const params = new URLSearchParams({ page: String(n), per_page: '50', sort })
      if (search) params.set('search', search)
      if (filterParam) params.set('filter', filterParam)
      if (selectedGroup) params.set('group', selectedGroup)
      if (selectedSubgroup) params.set('subgroup', selectedSubgroup)
      const res = await fetch(`${API_BASE}/history/products?${params}`, { headers: getAuthHeaders(), signal: req.controller.signal })
      if (!res.ok) throw new Error('HTTP ' + res.status)
      const d = await res.json()
      if (!Array.isArray(d?.products) || !Number.isInteger(d.total) || d.total < 0 ||
          !Number.isInteger(d.pages) || d.pages < 0 || d.page !== n ||
          d.products.some(p => !p || (typeof p.id !== 'string' && typeof p.id !== 'number'))) throw new Error('Unexpected history response')
      return d
        })(), new Promise((_, reject) => {
          timer = setTimeout(() => { req.controller.abort(); reject(new Error('History request timed out')) }, Math.max(0, deadline - Date.now()))
        })])
      } finally { clearTimeout(timer) }
    }
    try {
      let d = await loadPage(pageNum), found = d.products, firstTotal = d.total, firstPages = d.pages
      let last = pageNum
      if (!current()) return
      if (append && (req.total !== firstTotal || req.pages !== firstPages)) throw new Error("History changed during pagination")
      const end = isClientFilter ? firstPages : Math.min(restorePage, firstPages)
      // Favorites must be complete or explicitly fail; no silent first-page subset.
      if (end > 400) throw new Error('History page safety limit')
      for (let n = pageNum + 1; n <= end; n++) {
        if (!current()) return
        d = await loadPage(n)
        if (!current()) return
        if (d.total !== firstTotal || d.pages !== firstPages) throw new Error('History changed during pagination')
        found = [...found, ...d.products]; last = n
      }
      if (!current()) return
      const unique = values => [...new Map(values.map(p => [String(p.id), p])).values()]
      if (isClientFilter && unique(found).length !== firstTotal) throw new Error('Incomplete favorite history')
      setProducts(prev => unique(append ? [...prev, ...found] : found))
      req.total = firstTotal; req.pages = firstPages
      req.lastPage = last
      setTotalPages(firstPages); setTotal(firstTotal); setPage(last); setLoadError(null)
      if (restoring.current) {
        restoring.current = false
        const y = restore.current?.scrollY || 0
        restore.current = null
        requestAnimationFrame(() => { if (current()) window.scrollTo(0, y) })
      }
    } catch {
      if (current()) { setLoadError({ append, pageNum }); if (!append) { setProducts([]); setTotal(0); setTotalPages(0) } }
    } finally { req.pending = false; if (current()) { setLoading(false); setLoadingMore(false) } }
  }, [search, filterParam, sort, selectedGroup, selectedSubgroup, isClientFilter])
  useEffect(() => {
    const req = { generation: ++generation.current, controller: new AbortController(), pending: false }
    activeRequest.current = req; setPage(1); setTotalPages(0); setLoadingMore(false)
    fetchProducts(1, false, req, restoring.current ? (restore.current?.page || 1) : 1)
    return () => { req.controller.abort(); if (activeRequest.current === req) activeRequest.current = null }
  }, [fetchProducts, retry])
  useEffect(() => () => clearTimeout(searchTimeout.current), [])
  // Keep group chips aligned with the current history dataset.
  // When searching we expose the full catalog; otherwise show only groups with history.
  useEffect(() => {
    const controller = new AbortController()
    let alive = true
    setGroupError(false)
    const timer = setTimeout(() => controller.abort(), 45000)
    fetch(`${API_BASE}/groups?scope=${groupsScope}`, { signal: controller.signal })
      .then(r => { if (!r.ok) throw new Error('Groups unavailable'); return r.json() })
      .then(data => { if (!Array.isArray(data?.groups)) throw new Error('Invalid groups'); if (alive) { setAllGroups(data.groups); setLoadedGroupScope(groupsScope) } })
      .catch(() => { if (alive) setGroupError(true) })
      .finally(() => clearTimeout(timer))
    return () => { alive = false; clearTimeout(timer); controller.abort() }
  }, [groupsScope, groupRetry])

  useEffect(() => {
    if (!selectedGroup || loadedGroupScope !== groupsScope) return
    const groupExists = allGroups.some(g => g.name === selectedGroup)
    if (!groupExists) {
      setSelectedGroup(null)
      setSelectedSubgroup(null)
      return
    }
    if (!selectedSubgroup) return
    const group = allGroups.find(g => g.name === selectedGroup)
    const subgroupExists = group?.subgroups?.some(sg => sg.name === selectedSubgroup)
    if (!subgroupExists) {
      setSelectedSubgroup(null)
    }
  }, [allGroups, selectedGroup, selectedSubgroup, loadedGroupScope, groupsScope])

  // v1.7: Build group chips from allGroups
  const groupChips = useMemo(() => {
    if (loadedGroupScope !== groupsScope || !allGroups.length) return []
    return [
      { id: null, label: '🏷️ Все' },
      ...allGroups.map(g => ({ id: g.name, label: `${getCategoryEmoji(g.name)} ${g.name}` }))
    ]
  }, [allGroups, loadedGroupScope, groupsScope])

  // v1.7: Build subgroup chips for selected group
  const subgroupChips = useMemo(() => {
    if (!selectedGroup) return []
    const g = allGroups.find(g => g.name === selectedGroup)
    if (!g || !g.subgroups || g.subgroups.length < 2) return []
    return [
      { id: null, label: 'Все' },
      ...g.subgroups.map(sg => ({ id: sg.name, label: staleTypes.size ? sg.name : `${sg.name} (${sg.count})` }))
    ]
  }, [selectedGroup, allGroups, staleTypes])

  // Debounced search — auto-clear type filters so search isn't silently restricted
  const handleSearchChange = (e) => {
    const val = e.target.value
    setSearchInput(val)
    // Clear type filters when searching — users expect search to find across all types
    if (val && (activeTypes.size > 0 || specialFilter)) {
      setActiveTypes(new Set())
      setSpecialFilter(null)
    }
    if (searchTimeout.current) clearTimeout(searchTimeout.current)
    searchTimeout.current = setTimeout(() => setSearch(val), 300)
  }

  const clearSearch = () => {
    setSearchInput('')
    setSearch('')
    if (searchTimeout.current) clearTimeout(searchTimeout.current)
  }

  // Infinite scroll
  const handleScroll = useCallback(() => {
    if (loading || loadingMore || loadError || isClientFilter || page >= totalPages) return
    if (window.innerHeight + window.scrollY >= document.body.offsetHeight - 400) {
      fetchProducts(page + 1, true, activeRequest.current)
    }
  }, [loading, loadingMore, loadError, isClientFilter, page, totalPages, fetchProducts])

  useEffect(() => {
    window.addEventListener('scroll', handleScroll, { passive: true })
    return () => window.removeEventListener('scroll', handleScroll)
  }, [handleScroll])

  // Apply client-side favorites filter
  const favoriteIds = useMemo(() => new Set([...favorites].map(String)), [favorites])
  const visibleHistory = products.flatMap(p => {
    const staleCurrent = Object.hasOwn(TYPE_COLORS, p.currentSaleType)
      ? staleTypes.has(p.currentSaleType)
      : staleCurrentIds.has(String(p.id)) || (p.is_currently_on_sale && (p.last_sale_type ? staleTypes.has(p.last_sale_type) : staleTypes.size > 0))
    if (!staleCurrent) return [p]
    if (!(p.total_sale_count > 0)) return []
    return [{ ...p, currentSaleType: null, is_currently_on_sale: false, staleCurrent: true }]
  })
  const displayProducts = isClientFilter
    ? visibleHistory.filter(p => favoriteIds.has(String(p.id)))
    : visibleHistory

  const filteredCount = staleTypes.size > 0 || staleCurrentIds.size > 0
  const productCount = isClientFilter || filteredCount ? displayProducts.length : total
  return (
    <div className="history-page">
      {/* Header */}
      <div className="history-header">
        <div className="history-header-top">
          <button className="history-back-btn" onClick={onBack}>← Назад</button>
          <h1 className="history-title">📊 История скидок</h1>
          <div className="history-total">
            {(productCount > 0 || filteredCount) && <span>{filteredCount && !isClientFilter ? 'Показано ' : ''}{productCount.toLocaleString('ru-RU')} {productNoun(productCount)}</span>}
          </div>
        </div>

        {/* Search */}
        <div className="history-search-wrap">
          <span className="history-search-icon">🔍</span>
          <input
            type="text"
            className="history-search"
            placeholder="Поиск по товарам и категориям..."
            value={searchInput}
            onChange={handleSearchChange}
          />
          {searchInput && (
            <button className="history-search-clear" onClick={clearSearch}>✕</button>
          )}
        </div>

        {/* Filters + sort */}
        <div className="history-filters">
          <div className="history-filter-chips">
            {FILTERS.map(f => {
              const active = isChipActive(f.id)
              return (
                <button
                  key={f.id}
                  className={`history-chip ${active ? 'active' : ''}`}
                  onClick={() => handleFilterClick(f.id)}
                  // eslint-disable-next-line react/forbid-dom-props -- TODO(v1.27): active-filter chip theme tint is dynamic from f.color; refactor via data-color attr + CSS custom properties (--chip-bg, --chip-border, --chip-text)
                  style={active && f.color ? {
                    background: f.color + '33',
                    borderColor: f.color + '66',
                    color: f.color
                  } : {}}
                >
                  {f.label}
                  {/* Raw favorite IDs include hidden stale items; do not claim a total until sources recover. */}
                  {f.id === 'favorites' && !filteredCount && favorites.size > 0 && (
                    <span className="history-chip-count">{favorites.size}</span>
                  )}
                </button>
              )
            })}
          </div>
          <div className="history-sort">
            {SORTS.map(s => (
              <button
                key={s.id}
                className={`history-sort-btn ${sort === s.id ? 'active' : ''}`}
                onClick={() => setSort(s.id)}
              >
                {s.label}
              </button>
            ))}
          </div>
        </div>

        {groupError && <p role="alert">Не удалось загрузить категории <button className="history-chip active" onClick={() => setGroupRetry(n => n + 1)}>Повторить</button></p>}
        {/* v1.7: Group/Subgroup chips */}
        {groupChips.length > 0 && (
          <div className="history-group-chips">
            <div className="history-filter-chips">
              {groupChips.map(g => (
                <button
                  key={g.id ?? 'all'}
                  className={`history-chip ${selectedGroup === g.id ? 'active' : ''}`}
                  onClick={() => {
                    setSelectedGroup(g.id)
                    setSelectedSubgroup(null)
                  }}
                >
                  {g.label}
                </button>
              ))}
            </div>
            {subgroupChips.length > 0 && (
              <div className="history-filter-chips subgroup-row">
                {subgroupChips.map(sg => (
                  <button
                    key={sg.id ?? 'all-sg'}
                    className={`history-chip history-chip-sub ${selectedSubgroup === sg.id ? 'active' : ''}`}
                    onClick={() => setSelectedSubgroup(sg.id)}
                  >
                    {sg.label}
                  </button>
                ))}
              </div>
            )}
          </div>
        )}
      </div>

      {/* Product grid */}
      <div className="history-list" ref={listRef}>
        {loading ? (
          <div className="hcard-grid">
            {[...Array(6)].map((_, i) => (
              <div key={i} className="hcard-skeleton" />
            ))}
          </div>
        ) : loadError && !loadError.append ? (
          <div className="history-empty" role="alert">Не удалось загрузить историю <button className="history-chip active" onClick={() => setRetry(n => n + 1)}>Повторить</button></div>
        ) : displayProducts.length === 0 ? (
          <div className="history-empty">
            <div className="history-empty__icon">
              {specialFilter === 'favorites' ? '⭐' : '🔍'}
            </div>
            <div>
              {filteredCount && page < totalPages
                ? 'На загруженных страницах нет отображаемых товаров'
                : specialFilter === 'favorites'
                  ? 'Нет избранных товаров в истории'
                  : 'Ничего не найдено'}
            </div>
            {(searchInput || hasActiveFilter) && (
              <button
                className="history-chip active u-mt-3"
                onClick={() => { clearSearch(); setActiveTypes(new Set()); setSpecialFilter(null); setSelectedGroup(null); setSelectedSubgroup(null) }}
              >
                Сбросить фильтры
              </button>
            )}
          </div>
        ) : (
          <>
            <div className="hcard-grid">
              {displayProducts.map(p => (
                <HistoryCard
                  key={p.id}
                  product={p}
                  onClick={() => {
                    if (historyState) historyState.current = { searchInput, search, activeTypes: [...activeTypes], specialFilter, sort, selectedGroup, selectedSubgroup, page, scrollY: window.scrollY }
                    onOpenDetail(p.id)
                  }}
                  isFavorite={favorites.has(p.id)}
                  onToggleFavorite={onToggleFavorite}
                  searchActive={Boolean(search)}
                />
              ))}
            </div>

            {loadError?.append && <div className="history-loading-more" role="alert">Не удалось загрузить следующую страницу <button className="history-chip active" onClick={() => fetchProducts(loadError.pageNum, true, activeRequest.current)}>Повторить</button></div>}
            {loadingMore && (
              <div className="history-loading-more">Загрузка...</div>
            )}

            {page >= totalPages && displayProducts.length > 0 && (
              <div className="history-end">
                Показано {displayProducts.length}{filteredCount ? '' : ` из ${isClientFilter ? displayProducts.length : total}`}
              </div>
            )}
          </>
        )}
      </div>
      {filteredCount && !isClientFilter && !loading && !loadingMore && page < totalPages && (
        <button className="history-chip" onClick={() => fetchProducts(loadError?.pageNum || page + 1, true, activeRequest.current)}>Загрузить ещё</button>
      )}
    </div>
  )
}
