/**
 * Frontend Enums - Mirrored from Backend
 * 
 * These enums exactly match the backend enums from agent-server/framework/models/enums.py
 * to ensure perfect type alignment between frontend and backend.
 */

// === CORE MESSAGE & EXECUTION ENUMS ===

export enum MessageRole {
  SYSTEM = "system",
  USER = "user", 
  ASSISTANT = "assistant",
  TOOL = "tool"
}

// === THREE-FIELD STATUS SYSTEM (from TIMELINE_OVERVIEW.md) ===

/**
 * ChunkStage: "What phase of execution?"
 * Always present on every chunk
 */
export enum ChunkStage {
  START = "start",        // Beginning execution
  INPUT = "input",        // Processing input parameters  
  PROGRESS = "progress",  // Working on the task (with updates)
  RESULT = "result",      // Producing output/response
  CONTENT = "content",    // Content streaming (for tools that stream content)
  END = "end",            // Wrapping up execution
  ERROR = "error"         // Errors in any stage or system
}

/**
 * ChunkState: "Is it still running?"
 * Always present on every chunk
 */
export enum ChunkState {
  PENDING = "pending",     // Waiting to start
  ACTIVE = "active",       // Currently running
  COMPLETE = "complete",   // Finished (success or failure)
  CANCELLED = "cancelled", // Stopped early by user
  TIMEOUT = "timeout"      // Ran too long and stopped
}

/**
 * ChunkStatus: "How did it go?"
 * Only when there's something to assess
 */
export enum ChunkStatus {
  SUCCESS = "success",     // Worked perfectly
  WARNING = "warning",     // Worked but had issues
  ERROR = "error",         // Failed to work
  PARTIAL = "partial",     // Some parts worked, others didn't
  NEUTRAL = "neutral"      // No quality assessment yet
}

// === CALL TRACKING ===

export enum ExecutionType {
  AGENT = "agent",        // Agent execution (master or regular)
  SUB_AGENT = "sub_agent",  // Sub-agent execution
  TOOL = "tool",          // Tool execution
  SUB_TOOL = "sub_tool"   // Sub-tool execution (e.g., progress updates)
}

// === VISUAL & UI ENUMS ===

export enum VisualTreatment {
  NEUTRAL = "neutral",      // Gray icon, neutral background
  SUCCESS = "success",      // Green icon, neutral background  
  ERROR = "error",          // Red icon, neutral background
  ACTIVE = "active",        // Blue icon + animation, neutral background
  WARNING = "warning",      // Yellow/orange icon, neutral background
  INFO = "info"            // Blue icon (no animation), neutral background
}

export enum IconVariant {
  OUTLINE = "outline",
  SOLID = "solid"
}

export enum IconColor {
  BLUE = "blue",
  GREEN = "green", 
  RED = "red",
  YELLOW = "yellow",
  GRAY = "gray",
  PURPLE = "purple",
  INDIGO = "indigo",
  ORANGE = "orange"
}

// === OPERATIONAL ENUMS ===

export enum RetryStrategy {
  NONE = "none",          // No retries
  FIXED = "fixed",        // Retry with a fixed delay
  EXPONENTIAL = "exponential", // Retry with exponential backoff
  BACKOFF_DELAY = "backoff_delay" // Retry with a fixed delay
} 