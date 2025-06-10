import { IconName } from './icons';

/**
 * Universal Status System - Consolidated Frontend Status Types
 * Matches backend UniversalStatus enum exactly
 */
export type UniversalStatus = 
    | 'pending'     // Defined but not started
    | 'running'     // Currently executing  
    | 'completed'   // Finished successfully
    | 'failed'      // Encountered error
    | 'cancelled'   // Cancelled before completion
    | 'timeout'     // Timed out
    | 'skipped'     // Conditionally skipped
    | 'waiting'     // Waiting for dependency/input
    | 'queued';     // Queued for execution

/**
 * Legacy status strings that exist throughout the frontend
 * These get mapped to UniversalStatus for consistency
 */
export type LegacyStatus = 
    | 'processing'           // → running
    | 'in_progress'          // → running
    | 'success'              // → completed
    | 'error'                // → failed
    | 'streaming'            // → running
    | 'completed_refinement' // → completed
    | 'mixed'                // → special case handling
    | 'inadequate'           // → failed
    | 'approved'             // → completed;

/**
 * Visual treatment for status display
 * Separates status logic from visual presentation
 */
export type VisualTreatment = 
    | 'success'    // Green styling
    | 'error'      // Red styling  
    | 'active'     // Blue styling with animation
    | 'warning'    // Yellow styling
    | 'neutral'    // Gray styling
    | 'info';      // Blue styling without animation

/**
 * Status Configuration Interface
 * Defines how each status should be displayed
 */
export interface StatusConfig {
    text: string;                    // Display text
    badgeClasses: string;            // CSS classes for status badges
    iconClasses: string;             // CSS classes for status icons
    iconName: IconName;              // Icon to display
    isAnimated: boolean;             // Whether to show animations (ellipsis, pulse)
    visualTreatment: VisualTreatment;
}

/**
 * Universal Status Configuration
 * Single source of truth for all status display
 * PRESERVES EXACT CURRENT VISUAL STYLING
 */
export const STATUS_CONFIG: Record<UniversalStatus, StatusConfig> = {
    pending: { 
        text: 'Pending', 
        badgeClasses: 'bg-gray-100 text-gray-800 border border-gray-200',
        iconClasses: 'text-gray-500',
        iconName: IconName.CLOCK,
        isAnimated: false,
        visualTreatment: 'neutral'
    },
    running: { 
        text: 'Running', 
        badgeClasses: 'bg-blue-100 text-gray-800 border border-blue-200', // EXACT current "processing" styling
        iconClasses: 'text-blue-600',
        iconName: IconName.ARROW_PATH,
        isAnimated: true,  // Shows ellipsis animation
        visualTreatment: 'active'
    },
    completed: { 
        text: 'Done', 
        badgeClasses: 'bg-emerald-100 text-gray-800 border border-emerald-200', // EXACT current "completed" styling
        iconClasses: 'text-emerald-600',
        iconName: IconName.CHECK_CIRCLE,
        isAnimated: false,
        visualTreatment: 'success'
    },
    failed: { 
        text: 'Failed', 
        badgeClasses: 'bg-red-100 text-gray-800 border border-red-200', // EXACT current "error" styling
        iconClasses: 'text-red-600',
        iconName: IconName.X_CIRCLE,
        isAnimated: false,
        visualTreatment: 'error'
    },
    cancelled: { 
        text: 'Cancelled', 
        badgeClasses: 'bg-gray-100 text-gray-800 border border-gray-200',
        iconClasses: 'text-gray-500',
        iconName: IconName.X_CIRCLE,
        isAnimated: false,
        visualTreatment: 'neutral'
    },
    timeout: { 
        text: 'Timed Out', 
        badgeClasses: 'bg-red-100 text-gray-800 border border-red-200',
        iconClasses: 'text-red-600',
        iconName: IconName.CLOCK,
        isAnimated: false,
        visualTreatment: 'error'
    },
    skipped: { 
        text: 'Skipped', 
        badgeClasses: 'bg-gray-100 text-gray-800 border border-gray-200',
        iconClasses: 'text-gray-500',
        iconName: IconName.CLOCK,
        isAnimated: false,
        visualTreatment: 'neutral'
    },
    waiting: { 
        text: 'Waiting', 
        badgeClasses: 'bg-yellow-100 text-gray-800 border border-yellow-200',
        iconClasses: 'text-yellow-600',
        iconName: IconName.PAUSE,
        isAnimated: false,
        visualTreatment: 'warning'
    },
    queued: { 
        text: 'Queued', 
        badgeClasses: 'bg-yellow-100 text-gray-800 border border-yellow-200',
        iconClasses: 'text-yellow-600',
        iconName: IconName.QUEUE_LIST,
        isAnimated: false,
        visualTreatment: 'warning'
    }
} as const;

/**
 * Legacy Status Mapping for Backward Compatibility
 * Maps all existing frontend status strings to UniversalStatus
 */
export const LEGACY_STATUS_MAPPING: Record<LegacyStatus, UniversalStatus> = {
    'processing': 'running',
    'in_progress': 'running',
    'success': 'completed',
    'error': 'failed',
    'streaming': 'running',
    'completed_refinement': 'completed',
    'mixed': 'running',           // Special case - treat as running
    'inadequate': 'failed',       // Reflection result
    'approved': 'completed'       // Reflection result
};

/**
 * Map legacy status to universal status
 */
export function mapLegacyStatus(status: string): UniversalStatus {
    // If already universal status, return as-is
    if (STATUS_CONFIG.hasOwnProperty(status)) {
        return status as UniversalStatus;
    }
    
    // Map legacy status
    const mapped = LEGACY_STATUS_MAPPING[status as LegacyStatus];
    return mapped || 'pending'; // Fallback to pending
}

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

/**
 * Get status display configuration with context awareness
 */
export function getStatusDisplay(
    status: string, 
    context: StatusContext = 'tool'
): StatusConfig {
    const universalStatus = mapLegacyStatus(status);
    const config = STATUS_CONFIG[universalStatus];
    
    // Context-specific adjustments while preserving base styling
    if (context === 'stage' && universalStatus === 'running') {
        return {
            ...config,
            text: getStageRunningText(status) // "Planning...", "Thinking...", "Reflecting..."
        };
    }
    
    return config;
}

/**
 * Get appropriate running text for stages
 */
function getStageRunningText(originalStatus: string): string {
    const stageTexts: Record<string, string> = {
        'planning': 'Planning...',
        'thinking': 'Thinking...',
        'reflecting': 'Reflecting...',
        'streaming': 'Streaming...',
        'processing': 'Processing...'
    };
    
    return stageTexts[originalStatus] || 'Running...';
}

/**
 * Check if status should show animation
 */
export function isAnimatedStatus(status: string): boolean {
    const universalStatus = mapLegacyStatus(status);
    return STATUS_CONFIG[universalStatus].isAnimated;
}

/**
 * Get visual treatment for status
 */
export function getStatusVisualTreatment(status: string): VisualTreatment {
    const universalStatus = mapLegacyStatus(status);
    return STATUS_CONFIG[universalStatus].visualTreatment;
} 