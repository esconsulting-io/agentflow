/**
 * Form Helpers Utilities
 * 
 * Centralized utilities for form operations including change detection
 * to eliminate repetitive manual field comparisons.
 */

export function hasFormChanges<T extends Record<string, any>>(
  current: T, 
  original: T, 
  excludeFields: (keyof T)[] = []
): boolean {
  if (!current || !original) {
    return current !== original
  }
  
  const fieldsToCheck = Object.keys(current).filter(
    key => !excludeFields.includes(key)
  )
  
  return fieldsToCheck.some(field => {
    const currentValue = current[field]
    const originalValue = original[field] ?? ''
    
    // Handle different data types appropriately
    if (typeof currentValue === 'string' && typeof originalValue === 'string') {
      return currentValue.trim() !== originalValue.trim()
    }
    
    // For other types, use strict equality
    return currentValue !== originalValue
  })
}

export function deepEqual<T>(a: T, b: T): boolean {
  if (a === b) return true
  
  if (a === null || b === null || a === undefined || b === undefined) {
    return a === b
  }
  
  if (typeof a !== typeof b) return false
  
  if (typeof a !== 'object') return a === b
  
  if (Array.isArray(a) !== Array.isArray(b)) return false
  
  if (Array.isArray(a)) {
    const arrA = a as any[]
    const arrB = b as any[]
    if (arrA.length !== arrB.length) return false
    return arrA.every((item, index) => deepEqual(item, arrB[index]))
  }
  
  const objA = a as Record<string, any>
  const objB = b as Record<string, any>
  
  const keysA = Object.keys(objA)
  const keysB = Object.keys(objB)
  
  if (keysA.length !== keysB.length) return false
  
  return keysA.every(key => 
    keysB.includes(key) && deepEqual(objA[key], objB[key])
  )
}

export function normalizeFormData<T extends Record<string, any>>(data: T): T {
  const normalized = { ...data } as any
  
  // Normalize string fields
  Object.keys(normalized).forEach(key => {
    const value = normalized[key]
    if (typeof value === 'string') {
      normalized[key] = value.trim() || undefined
    }
  })
  
  return normalized
}

export function getChangedFields<T extends Record<string, any>>(
  current: T,
  original: T,
  excludeFields: (keyof T)[] = []
): Array<keyof T> {
  if (!current || !original) return []
  
  const fieldsToCheck = Object.keys(current).filter(
    key => !excludeFields.includes(key)
  )
  
  return fieldsToCheck.filter(field => {
    const currentValue = current[field]
    const originalValue = original[field] ?? ''
    
    if (typeof currentValue === 'string' && typeof originalValue === 'string') {
      return currentValue.trim() !== originalValue.trim()
    }
    
    return currentValue !== originalValue
  })
} 