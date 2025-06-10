import { ref, computed, watch, onUnmounted } from 'vue'

// Generic memoization cache
interface MemoCache<T> {
  value: T
  timestamp: number
  hitCount: number
}

// Memoization configuration
interface MemoConfig {
  maxSize?: number
  ttl?: number // Time to live in milliseconds
  maxAge?: number // Maximum age before cleanup
}

// LRU Cache implementation
class LRUCache<T> {
  private cache = new Map<string, MemoCache<T>>()
  private maxSize: number
  private ttl: number

  constructor(maxSize = 100, ttl = 5 * 60 * 1000) { // 5 minutes default TTL
    this.maxSize = maxSize
    this.ttl = ttl
  }

  get(key: string): T | undefined {
    const item = this.cache.get(key)
    if (!item) return undefined

    // Check if expired
    if (Date.now() - item.timestamp > this.ttl) {
      this.cache.delete(key)
      return undefined
    }

    // Update hit count and move to end (LRU)
    item.hitCount++
    this.cache.delete(key)
    this.cache.set(key, item)
    
    return item.value
  }

  set(key: string, value: T): void {
    // Remove oldest items if at max capacity
    if (this.cache.size >= this.maxSize) {
      const firstKey = this.cache.keys().next().value
      if (firstKey !== undefined) {
        this.cache.delete(firstKey)
      }
    }

    this.cache.set(key, {
      value,
      timestamp: Date.now(),
      hitCount: 1
    })
  }

  clear(): void {
    this.cache.clear()
  }

  size(): number {
    return this.cache.size
  }

  getStats() {
    const items = Array.from(this.cache.values())
    const totalHits = items.reduce((sum, item) => sum + item.hitCount, 0)
    const avgAge = items.length > 0 
      ? items.reduce((sum, item) => sum + (Date.now() - item.timestamp), 0) / items.length 
      : 0

    return {
      size: this.cache.size,
      maxSize: this.maxSize,
      totalHits,
      averageAge: avgAge,
      oldestItem: Math.max(...items.map(item => Date.now() - item.timestamp), 0)
    }
  }

  // Cleanup expired items
  cleanup(): number {
    const now = Date.now()
    let cleaned = 0
    
    for (const [key, item] of this.cache.entries()) {
      if (now - item.timestamp > this.ttl) {
        this.cache.delete(key)
        cleaned++
      }
    }
    
    return cleaned
  }
}

// Global cache instances
const computationCache = new LRUCache<any>(200, 10 * 60 * 1000) // 10 min TTL
const transformationCache = new LRUCache<any>(100, 5 * 60 * 1000) // 5 min TTL
const parsingCache = new LRUCache<any>(50, 15 * 60 * 1000) // 15 min TTL

// Simple function memoization
export function memoize<Args extends any[], Return>(
  fn: (...args: Args) => Return,
  keyFn?: (...args: Args) => string,
  cache: LRUCache<Return> = computationCache
) {
  const generateKey = keyFn || ((...args: Args) => JSON.stringify(args))

  return (...args: Args): Return => {
    const key = generateKey(...args)
    const cached = cache.get(key)

    if (cached !== undefined) {
      return cached
    }

    const result = fn(...args)
    cache.set(key, result)
    return result
  }
}

// Async function memoization
export function memoizeAsync<Args extends any[], Return>(
  fn: (...args: Args) => Promise<Return>,
  keyFn?: (...args: Args) => string,
  cache: LRUCache<Promise<Return>> = computationCache
) {
  const generateKey = keyFn || ((...args: Args) => JSON.stringify(args))

  return async (...args: Args): Promise<Return> => {
    const key = generateKey(...args)
    const cached = cache.get(key)

    if (cached !== undefined) {
      return await cached
    }

    const promise = fn(...args)
    cache.set(key, promise)
    
    // Remove from cache if promise rejects
    promise.catch(() => {
      cache.set(key, Promise.reject())
    })

    return await promise
  }
}

// Memoized computed for Vue components
export function memoizedComputed<T>(
  getter: () => T,
  deps: any[] = [],
  config: MemoConfig = {}
) {
  const cache = new LRUCache<T>(config.maxSize || 50, config.ttl || 5 * 60 * 1000)
  const depsKey = ref(JSON.stringify(deps))
  
  const result = computed(() => {
    const key = depsKey.value
    const cached = cache.get(key)
    
    if (cached !== undefined) {
      return cached
    }
    
    const value = getter()
    cache.set(key, value)
    return value
  })

  // Update key when dependencies change
  watch(deps, (newDeps) => {
    depsKey.value = JSON.stringify(newDeps)
  }, { deep: true })

  return result
}

// Specialized memoization for common use cases

// Memoize markdown parsing
export const memoizedMarkdownParse = memoize(
  (content: string): string => {
    // This would integrate with your markdown parser
    // For now, returning the content as-is
    return content
  },
  (content: string) => `markdown_${content.length}_${content.slice(0, 50)}`,
  parsingCache
)

// Memoize JSON parsing
export const memoizedJSONParse = memoize(
  (jsonString: string): any => {
    try {
      return JSON.parse(jsonString)
    } catch (e) {
      console.error('JSON parse error:', e)
      return null
    }
  },
  (jsonString: string) => `json_${jsonString.length}_${jsonString.slice(0, 50)}`,
  parsingCache
)

// Memoize status/icon resolution
export const memoizedStatusResolution = memoize(
  (status: string, context: string): any => {
    // This would integrate with your status resolution logic
    return { status, context }
  },
  (status: string, context: string) => `status_${status}_${context}`,
  transformationCache
)

// Memoize timeline event processing
export const memoizedTimelineProcessing = memoize(
  (events: any[]): any[] => {
    // Expensive timeline processing logic
    return events.sort((a, b) => {
      const timestampA = ('timestamp' in a) ? (a.timestamp || 0) : 0
      const timestampB = ('timestamp' in b) ? (b.timestamp || 0) : 0
      
      if (timestampA !== timestampB) {
        return timestampA - timestampB
      }
      
      return a.id.localeCompare(b.id)
    })
  },
  (events: any[]) => `timeline_${events.length}_${events.map(e => e.id).join('_').slice(0, 100)}`,
  computationCache
)

// Memory management utilities
export function useMemoryManagement() {
  let cleanupInterval: number | null = null

  const startPeriodicCleanup = (intervalMs = 5 * 60 * 1000) => { // 5 minutes
    if (cleanupInterval) return

    cleanupInterval = window.setInterval(() => {
      const computationCleaned = computationCache.cleanup()
      const transformationCleaned = transformationCache.cleanup()
      const parsingCleaned = parsingCache.cleanup()
      
      console.debug('Cache cleanup:', {
        computation: computationCleaned,
        transformation: transformationCleaned,
        parsing: parsingCleaned
      })
    }, intervalMs)
  }

  const stopPeriodicCleanup = () => {
    if (cleanupInterval) {
      clearInterval(cleanupInterval)
      cleanupInterval = null
    }
  }

  const clearAllCaches = () => {
    computationCache.clear()
    transformationCache.clear()
    parsingCache.clear()
  }

  const getCacheStats = () => ({
    computation: computationCache.getStats(),
    transformation: transformationCache.getStats(),
    parsing: parsingCache.getStats()
  })

  // Cleanup on unmount
  onUnmounted(() => {
    stopPeriodicCleanup()
  })

  return {
    startPeriodicCleanup,
    stopPeriodicCleanup,
    clearAllCaches,
    getCacheStats
  }
}

// Performance monitoring for memoization
export function useMemoizationStats() {
  const stats = ref({
    hits: 0,
    misses: 0,
    efficiency: 0
  })

  const recordHit = () => {
    stats.value.hits++
    updateEfficiency()
  }

  const recordMiss = () => {
    stats.value.misses++
    updateEfficiency()
  }

  const updateEfficiency = () => {
    const total = stats.value.hits + stats.value.misses
    stats.value.efficiency = total > 0 ? (stats.value.hits / total) * 100 : 0
  }

  const reset = () => {
    stats.value.hits = 0
    stats.value.misses = 0
    stats.value.efficiency = 0
  }

  return {
    stats,
    recordHit,
    recordMiss,
    reset
  }
} 