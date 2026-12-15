import React, { useMemo, useRef } from 'react'
import { useVirtualizer } from '@tanstack/react-virtual'

/**
 * Flow-preserving virtualized card/grid container powered by `@tanstack/react-virtual`.
 * Falls back to standard flow layout when item count is within `threshold`, and mounts a
 * bounded scroll window with spacer padding for large card sets without breaking card heights
 * or responsive CSS grids.
 */
export default function VirtualizedCardList({
  items = [],
  renderItem,
  getItemKey,
  estimateSize = 240,
  threshold = 24,
  overscan = 6,
  columns = 1,
  className = 'space-y-3',
  scrollClassName = 'max-h-[72vh] overflow-y-auto pr-1',
}) {
  const scrollRef = useRef(null)
  const colCount = Math.max(1, Number(columns) || 1)
  const rowCount = Math.ceil(items.length / colCount)
  const shouldVirtualize = items.length > threshold

  const rowVirtualizer = useVirtualizer({
    count: shouldVirtualize ? rowCount : 0,
    getScrollElement: () => scrollRef.current,
    estimateSize: () => estimateSize,
    overscan,
    initialRect: { width: 1200, height: 720 },
  })

  const virtualRows = shouldVirtualize ? rowVirtualizer.getVirtualItems() : []
  const { visibleItems, offsetStart, paddingTop, paddingBottom } = useMemo(() => {
    if (!shouldVirtualize) {
      return {
        visibleItems: items,
        offsetStart: 0,
        paddingTop: 0,
        paddingBottom: 0,
      }
    }
    if (virtualRows.length === 0) {
      const cap = Math.min(items.length, Math.max(colCount * 4, 12))
      return {
        visibleItems: items.slice(0, cap),
        offsetStart: 0,
        paddingTop: 0,
        paddingBottom: 0,
      }
    }
    const firstRow = virtualRows[0]
    const lastRow = virtualRows[virtualRows.length - 1]
    const startIdx = firstRow.index * colCount
    const endIdx = Math.min(items.length, (lastRow.index + 1) * colCount)
    const topPad = Math.max(0, firstRow.start)
    const bottomPad = Math.max(0, rowVirtualizer.getTotalSize() - lastRow.end)
    return {
      visibleItems: items.slice(startIdx, endIdx),
      offsetStart: startIdx,
      paddingTop: topPad,
      paddingBottom: bottomPad,
    }
  }, [shouldVirtualize, virtualRows, items, colCount, rowVirtualizer])

  if (!items || items.length === 0) return null

  if (!shouldVirtualize) {
    return (
      <div className={className} data-virtualized="false">
        {items.map((item, idx) => (
          <React.Fragment key={getItemKey ? getItemKey(item, idx) : idx}>
            {renderItem(item, idx)}
          </React.Fragment>
        ))}
      </div>
    )
  }

  return (
    <div
      ref={scrollRef}
      className={scrollClassName}
      data-virtualized="true"
      data-total-items={items.length}
    >
      {paddingTop > 0 && <div aria-hidden="true" style={{ height: `${paddingTop}px` }} />}
      <div className={className}>
        {visibleItems.map((item, idx) => {
          const absIdx = offsetStart + idx
          return (
            <React.Fragment key={getItemKey ? getItemKey(item, absIdx) : absIdx}>
              {renderItem(item, absIdx)}
            </React.Fragment>
          )
        })}
      </div>
      {paddingBottom > 0 && <div aria-hidden="true" style={{ height: `${paddingBottom}px` }} />}
    </div>
  )
}
