/**
 * Status Context Types
 * Different contexts where statuses are displayed
 */
export type StatusContext = 
    | 'tool'          // Tool execution status
    | 'stage'         // Planning, thinking, reflection stages  
    | 'agent'         // Agent execution status
    | 'message'       // Message-level status
    | 'progress'      // Progress indicators
    | 'timeline';     // Timeline events 