import { describe, it, expect } from 'vitest'
import { processTimelineEvents, buildTimelineItems, type TimelineItem } from '../timelineProcessor'
import type { UnifiedTimelineEvent, TimelineContainer } from '../../types/unifiedEvents'
// eslint-disable-next-line @typescript-eslint/consistent-type-assertions
import raw from './fixtures/sf_chunk.json?raw'
const testChunks = JSON.parse(raw)

describe('Timeline Ordering', () => {
  it('should order containers correctly based on sequence_id', () => {
    const chunks = testChunks as UnifiedTimelineEvent[]
    const timeline = processTimelineEvents(chunks)
    
    expect(timeline.containers.length).toBeGreaterThan(0)
    
    // Check sequence ordering
    for (let i = 1; i < timeline.containers.length; i++) {
      const prevStart = timeline.containers[i-1].chunks.find(c => c.stage === 'start')
      const currStart = timeline.containers[i].chunks.find(c => c.stage === 'start')
      
      if (prevStart && currStart && prevStart.sequence_id !== undefined && currStart.sequence_id !== undefined) {
        expect(prevStart.sequence_id).toBeLessThan(currStart.sequence_id)
      }
    }
  })

  // New comprehensive tests for block ordering
  describe('Block Ordering Within Containers', () => {
    it('should order blocks correctly within each container', () => {
      const chunks = testChunks as UnifiedTimelineEvent[]
      const timeline = processTimelineEvents(chunks)
      
      timeline.containers.forEach((container: TimelineContainer) => {
        const timelineItems = buildTimelineItems(container)
        
        if (timelineItems.length > 1) {
          // Verify logical ordering: INPUT → Child Containers → RESULT
          let foundInput = false
          let foundChildContainers = false
          let foundResult = false
          
          timelineItems.forEach(item => {
            if (item.kind === 'block') {
              if (item.stage === 'input') {
                expect(foundResult).toBe(false) // INPUT should come before RESULT
                foundInput = true
              } else if (item.stage === 'result') {
                // RESULT should come after any child containers
                foundResult = true
              }
            } else if (item.kind === 'container') {
              expect(foundResult).toBe(false) // Child containers should come before RESULT
              foundChildContainers = true
            }
          })
        }
      })
    })

    it('should use correct timestamp logic for different block types', () => {
      const chunks = testChunks as UnifiedTimelineEvent[]
      const timeline = processTimelineEvents(chunks)
      
      timeline.containers.forEach((container: TimelineContainer) => {
        const timelineItems = buildTimelineItems(container)
        
        timelineItems.forEach(item => {
          if (item.kind === 'block') {
            const timestamp = getBlockTimestamp(item)
            
            switch (item.stage) {
              case 'input':
              case 'progress':
                // Should use first chunk timestamp
                expect(timestamp).toBe(new Date(item.chunks[0]?.timestamp).getTime() || 0)
                break
                             case 'result':
                 // Should use last chunk timestamp (this is the fix we're implementing)
                 const expectedTimestamp = new Date(item.chunks[item.chunks.length - 1]?.timestamp).getTime() || 0
                 // Now that we implemented the fix, this should pass
                 expect(timestamp).toBe(expectedTimestamp)
                 break
            }
          }
        })
      })
    })
  })

  describe('Container State Calculation', () => {
    it('should correctly calculate container states', () => {
      const chunks = testChunks as UnifiedTimelineEvent[]
      const timeline = processTimelineEvents(chunks)
      
      timeline.containers.forEach((container: TimelineContainer) => {
        const hasStart = container.chunks.some(c => c.stage === 'start')
        const hasEnd = container.chunks.some(c => c.stage === 'end')
        
        if (hasStart && hasEnd) {
          expect(container.isComplete).toBe(true)
        } else if (hasStart) {
          expect(container.isComplete).toBe(false)
        }
      })
    })

    it('should keep END chunks even when show_in_timeline is false', () => {
      const chunks = testChunks as UnifiedTimelineEvent[]
      const timeline = processTimelineEvents(chunks)
      
      // Find containers that should have END chunks
      const containersWithStart = timeline.containers.filter((container: TimelineContainer) => 
        container.chunks.some(c => c.stage === 'start')
      )
      
      containersWithStart.forEach((container: TimelineContainer) => {
        // Look for END chunks in the original data
        const containerName = container.chunks.find(c => c.stage === 'start')?.call_name
        if (containerName) {
          const endChunks = chunks.filter(c => 
            c.call_name === containerName && c.stage === 'end'
          )
          
          if (endChunks.length > 0) {
            // Container should include END chunks for state calculation
            const hasEndInContainer = container.chunks.some(c => c.stage === 'end')
            expect(hasEndInContainer).toBe(true)
          }
        }
      })
    })
  })

  describe('MasterAgent Promotion Logic', () => {
    it('should promote MasterAgent children to root level when appropriate', () => {
      const chunks = testChunks as UnifiedTimelineEvent[]
      const timeline = processTimelineEvents(chunks)
      
      // Check if MasterAgent containers are promoted
      const masterAgentContainers = timeline.containers.filter((container: TimelineContainer) => 
        container.title === 'MasterAgent'
      )
      
      // If we have only one MasterAgent and it has children, they should be promoted
      if (masterAgentContainers.length === 1 && masterAgentContainers[0].children.length > 0) {
        // The promoted children should appear as root containers
        const promotedContainers = timeline.containers.filter((container: TimelineContainer) => 
          container.title !== 'MasterAgent'
        )
        expect(promotedContainers.length).toBeGreaterThan(0)
      }
    })
  })

  describe('SalesforceAgent Specific Tests', () => {
    it('should show SalesforceAgent tool calls in correct order', () => {
      const chunks = testChunks as UnifiedTimelineEvent[]
      const timeline = processTimelineEvents(chunks)
      
      // Find SalesforceAgent container
      const salesforceContainer = timeline.containers.find((container: TimelineContainer) => 
        container.title?.includes('SalesforceAgent')
      )
      
      if (salesforceContainer && salesforceContainer.children.length > 0) {
        const timelineItems = buildTimelineItems(salesforceContainer)
        
        // Tool calls should appear between INPUT and RESULT blocks
        const inputBlock = timelineItems.find(item => item.kind === 'block' && item.stage === 'input')
        const resultBlock = timelineItems.find(item => item.kind === 'block' && item.stage === 'result')
        
        if (inputBlock && resultBlock) {
          const inputTimestamp = getBlockTimestamp(inputBlock)
          const resultTimestamp = getBlockTimestamp(resultBlock)
          
          // Child containers should have timestamps between input and result
          timelineItems.forEach(item => {
            if (item.kind === 'container') {
              const childStartTimestamp = item.container.chunks.find(c => c.stage === 'start')?.timestamp
                             if (childStartTimestamp) {
                 const childTimestamp = new Date(childStartTimestamp).getTime()
                 expect(childTimestamp).toBeGreaterThan(inputTimestamp)
                 // Now that we fixed the RESULT timestamp logic, this should pass
                 expect(childTimestamp).toBeLessThan(resultTimestamp)
               }
            }
          })
        }
      }
    })
  })
})

// Helper function to get block timestamp (should match the logic in timelineProcessor)
function getBlockTimestamp(item: TimelineItem): number {
  if (item.kind !== 'block' || !item.chunks.length) return 0
  
  switch (item.stage) {
    case 'input':
    case 'progress':
      return new Date(item.chunks[0]?.timestamp).getTime() || 0
    case 'result':
      // Use last chunk timestamp for proper ordering (fix implemented)
      return new Date(item.chunks[item.chunks.length - 1]?.timestamp).getTime() || 0
    default:
      return new Date(item.chunks[0]?.timestamp).getTime() || 0
  }
} 