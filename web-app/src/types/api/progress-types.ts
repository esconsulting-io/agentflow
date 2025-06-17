/**
 * Progress and Phase Types
 * 
 * Types for handling progress tracking and phase management
 * across all stage types (tools, planning, thinking, etc.)
 */

// === UNIVERSAL PROGRESS ENUMS ===

export type PhaseStatus = 'pending' | 'running' | 'completed' | 'failed' | 'cancelled' | 'skipped';
export type VisualTreatment = 'neutral' | 'success' | 'error' | 'active' | 'warning' | 'info';

// === TOOL-SPECIFIC PROGRESS TYPES ===

export interface ToolPhase {
  phase: string;                           // Unique phase identifier
  phase_name: string;                      // Human-readable phase name
  status: PhaseStatus;                     // Universal status using enum
  visual: VisualTreatment;                 // Visual treatment for frontend
  message: string;                         // Current status message
  duration_ms?: number;                    // Phase duration (when completed)
  timestamp: number;                       // When this phase was last updated
  metadata: {
    iteration?: number;
    total_iterations?: number;
    progress_percent?: number;
    error?: string;
    [key: string]: any;
  };
}

export interface ToolProgressState {
  tool_call_id: string;
  tool_name: string;
  phases: ToolPhase[];
  is_expanded: boolean;
  current_phase?: string;                  // Currently active phase
  last_updated: number;                    // Timestamp of last progress update
}

export interface EnhancedToolResponse {
  name: string;
  call_id: string;
  result: any;
  error?: string;
  error_type?: string;
  progress?: ToolProgressState;
}

// === PROGRESS UTILITY FUNCTIONS ===

/**
 * Get appropriate visual treatment for status
 */
export function getVisualForStatus(status: PhaseStatus): VisualTreatment {
  switch (status) {
    case 'running': return 'active';
    case 'completed': return 'success';
    case 'failed': return 'error';
    case 'cancelled': return 'warning';
    case 'skipped': return 'warning';
    case 'pending':
    default:
      return 'neutral';
  }
} 