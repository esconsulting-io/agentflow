import { ref, computed, reactive, nextTick, onMounted, onUnmounted } from 'vue'

interface VirtualScrollConfig {
  itemHeight: number
  containerHeight: number
  overscan?: number
  threshold?: number
}

interface VirtualItem {
  index: number
  offsetTop: number
  height: number
}

export function useVirtualScrolling<T>(
  items: readonly T[],
  config: VirtualScrollConfig
) {
  const containerRef = ref<HTMLElement>()
  const scrollTop = ref(0)
  const containerHeight = ref(config.containerHeight)
  
  // Configuration with defaults
  const itemHeight = config.itemHeight
  const overscan = config.overscan || 5
  const threshold = config.threshold || 50

  // Reactive state
  const state = reactive({
    isScrolling: false,
    scrollDirection: 'down' as 'up' | 'down',
    lastScrollTop: 0
  })

  // Calculate visible range
  const visibleRange = computed(() => {
    const containerHeightValue = containerHeight.value
    const scrollTopValue = scrollTop.value

    const startIndex = Math.max(0, Math.floor(scrollTopValue / itemHeight) - overscan)
    const endIndex = Math.min(
      items.length - 1,
      Math.ceil((scrollTopValue + containerHeightValue) / itemHeight) + overscan
    )

    return { startIndex, endIndex }
  })

  // Virtual items to render
  const virtualItems = computed(() => {
    const { startIndex, endIndex } = visibleRange.value
    const result: VirtualItem[] = []

    for (let i = startIndex; i <= endIndex; i++) {
      result.push({
        index: i,
        offsetTop: i * itemHeight,
        height: itemHeight
      })
    }

    return result
  })

  // Total height for scrollbar
  const totalHeight = computed(() => items.length * itemHeight)

  // Offset for container positioning
  const offsetY = computed(() => visibleRange.value.startIndex * itemHeight)

  // Scroll event handler with performance optimizations
  let scrollTimer: number | null = null
  const handleScroll = (event: Event) => {
    const target = event.target as HTMLElement
    const newScrollTop = target.scrollTop

    // Update scroll direction
    state.scrollDirection = newScrollTop > state.lastScrollTop ? 'down' : 'up'
    state.lastScrollTop = newScrollTop
    scrollTop.value = newScrollTop

    // Scrolling state management
    state.isScrolling = true
    if (scrollTimer) {
      clearTimeout(scrollTimer)
    }
    scrollTimer = window.setTimeout(() => {
      state.isScrolling = false
    }, 150)
  }

  // Scroll to specific index
  const scrollToIndex = (index: number, alignment: 'start' | 'center' | 'end' = 'start') => {
    if (!containerRef.value) return

    let targetScrollTop: number

    switch (alignment) {
      case 'center':
        targetScrollTop = index * itemHeight - containerHeight.value / 2 + itemHeight / 2
        break
      case 'end':
        targetScrollTop = index * itemHeight - containerHeight.value + itemHeight
        break
      default: // 'start'
        targetScrollTop = index * itemHeight
    }

    containerRef.value.scrollTop = Math.max(0, Math.min(targetScrollTop, totalHeight.value - containerHeight.value))
  }

  // Get item at specific index for rendering
  const getVirtualItem = (virtualItem: VirtualItem) => {
    return {
      item: items[virtualItem.index],
      index: virtualItem.index,
      style: {
        position: 'absolute' as const,
        top: `${virtualItem.offsetTop}px`,
        height: `${virtualItem.height}px`,
        width: '100%'
      }
    }
  }

  // Resize observer for dynamic container sizing
  let resizeObserver: ResizeObserver | null = null

  onMounted(() => {
    if (containerRef.value) {
      // Set up scroll listener
      containerRef.value.addEventListener('scroll', handleScroll, { passive: true })

      // Set up resize observer
      resizeObserver = new ResizeObserver((entries) => {
        for (const entry of entries) {
          containerHeight.value = entry.contentRect.height
        }
      })
      resizeObserver.observe(containerRef.value)
    }
  })

  onUnmounted(() => {
    if (containerRef.value) {
      containerRef.value.removeEventListener('scroll', handleScroll)
    }
    if (resizeObserver) {
      resizeObserver.disconnect()
    }
    if (scrollTimer) {
      clearTimeout(scrollTimer)
    }
  })

  // Performance monitoring
  const getPerformanceStats = () => ({
    totalItems: items.length,
    visibleItems: virtualItems.value.length,
    renderRatio: virtualItems.value.length / items.length,
    scrollTop: scrollTop.value,
    containerHeight: containerHeight.value
  })

  return {
    // Refs
    containerRef,
    
    // State
    scrollTop,
    isScrolling: computed(() => state.isScrolling),
    scrollDirection: computed(() => state.scrollDirection),
    
    // Virtual data
    virtualItems,
    totalHeight,
    offsetY,
    visibleRange,
    
    // Methods
    scrollToIndex,
    getVirtualItem,
    getPerformanceStats,
    
    // Container style for virtual scrolling
    containerStyle: computed(() => ({
      height: `${containerHeight.value}px`,
      overflow: 'auto',
      position: 'relative' as const
    })),
    
    // Spacer style for total height
    spacerStyle: computed(() => ({
      height: `${totalHeight.value}px`,
      position: 'relative' as const
    }))
  }
} 