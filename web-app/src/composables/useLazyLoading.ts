import { ref, computed, onMounted, onUnmounted, nextTick } from 'vue'

interface LazyLoadConfig {
  threshold?: number
  rootMargin?: string
  triggerOnce?: boolean
  fallbackDelay?: number
}

interface LazyItem {
  id: string
  isVisible: boolean
  hasLoaded: boolean
  element?: HTMLElement
}

export function useLazyLoading(config: LazyLoadConfig = {}) {
  const {
    threshold = 0.1,
    rootMargin = '50px',
    triggerOnce = true,
    fallbackDelay = 100
  } = config

  const lazyItems = ref<Map<string, LazyItem>>(new Map())
  const observer = ref<IntersectionObserver | null>(null)

  // Initialize intersection observer
  const initializeObserver = () => {
    if (typeof window === 'undefined' || !('IntersectionObserver' in window)) {
      return false
    }

    observer.value = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          const id = entry.target.getAttribute('data-lazy-id')
          if (!id) return

          const item = lazyItems.value.get(id)
          if (!item) return

          const isVisible = entry.isIntersecting
          
          // Update visibility
          item.isVisible = isVisible
          
          // Mark as loaded when visible
          if (isVisible && !item.hasLoaded) {
            item.hasLoaded = true
            
            // Stop observing if triggerOnce is true
            if (triggerOnce) {
              observer.value?.unobserve(entry.target)
            }
          }

          // Update the reactive map
          lazyItems.value.set(id, { ...item })
        })
      },
      {
        threshold,
        rootMargin
      }
    )

    return true
  }

  // Register an element for lazy loading
  const registerLazyItem = (id: string, element?: HTMLElement) => {
    const item: LazyItem = {
      id,
      isVisible: false,
      hasLoaded: false,
      element
    }

    lazyItems.value.set(id, item)

    if (element && observer.value) {
      element.setAttribute('data-lazy-id', id)
      observer.value.observe(element)
    } else if (!observer.value) {
      // Fallback: load after delay if no observer
      setTimeout(() => {
        const currentItem = lazyItems.value.get(id)
        if (currentItem && !currentItem.hasLoaded) {
          currentItem.hasLoaded = true
          currentItem.isVisible = true
          lazyItems.value.set(id, { ...currentItem })
        }
      }, fallbackDelay)
    }

    return item
  }

  // Unregister an element
  const unregisterLazyItem = (id: string) => {
    const item = lazyItems.value.get(id)
    if (item?.element && observer.value) {
      observer.value.unobserve(item.element)
    }
    lazyItems.value.delete(id)
  }

  // Check if item should be loaded
  const shouldLoad = (id: string): boolean => {
    const item = lazyItems.value.get(id)
    return item?.hasLoaded || false
  }

  // Check if item is visible
  const isVisible = (id: string): boolean => {
    const item = lazyItems.value.get(id)
    return item?.isVisible || false
  }

  // Force load an item
  const forceLoad = (id: string) => {
    const item = lazyItems.value.get(id)
    if (item && !item.hasLoaded) {
      item.hasLoaded = true
      item.isVisible = true
      lazyItems.value.set(id, { ...item })
    }
  }

  // Get loading stats
  const getLoadingStats = () => {
    const total = lazyItems.value.size
    const loaded = Array.from(lazyItems.value.values()).filter(item => item.hasLoaded).length
    const visible = Array.from(lazyItems.value.values()).filter(item => item.isVisible).length

    return {
      total,
      loaded,
      visible,
      loadedPercentage: total > 0 ? (loaded / total) * 100 : 0,
      visiblePercentage: total > 0 ? (visible / total) * 100 : 0
    }
  }

  // Lifecycle management
  onMounted(() => {
    const hasObserver = initializeObserver()
    if (!hasObserver) {
      console.warn('IntersectionObserver not available, falling back to immediate loading')
    }
  })

  onUnmounted(() => {
    if (observer.value) {
      observer.value.disconnect()
    }
    lazyItems.value.clear()
  })

  return {
    // State
    lazyItems: computed(() => lazyItems.value),
    
    // Methods
    registerLazyItem,
    unregisterLazyItem,
    shouldLoad,
    isVisible,
    forceLoad,
    getLoadingStats,
    
    // Computed helpers
    totalItems: computed(() => lazyItems.value.size),
    loadedItems: computed(() => 
      Array.from(lazyItems.value.values()).filter(item => item.hasLoaded).length
    ),
    visibleItems: computed(() => 
      Array.from(lazyItems.value.values()).filter(item => item.isVisible).length
    )
  }
}

// Composable for lazy loading images specifically
export function useLazyImages(config: LazyLoadConfig = {}) {
  const { registerLazyItem, shouldLoad, isVisible } = useLazyLoading(config)

  const loadImage = (src: string, id: string): Promise<string> => {
    return new Promise((resolve, reject) => {
      if (shouldLoad(id)) {
        const img = new Image()
        img.onload = () => resolve(src)
        img.onerror = () => reject(new Error(`Failed to load image: ${src}`))
        img.src = src
      } else {
        // Return placeholder or empty string
        resolve('')
      }
    })
  }

  return {
    registerLazyItem,
    shouldLoad,
    isVisible,
    loadImage
  }
}

// Composable for lazy loading components
export function useLazyComponents(config: LazyLoadConfig = {}) {
  const { registerLazyItem, shouldLoad, isVisible } = useLazyLoading(config)

  const createLazyComponent = (loader: () => Promise<any>, id: string) => {
    return computed(() => {
      if (shouldLoad(id)) {
        return loader()
      }
      return null
    })
  }

  return {
    registerLazyItem,
    shouldLoad,
    isVisible,
    createLazyComponent
  }
} 