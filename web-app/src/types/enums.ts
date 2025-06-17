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

// === UNIVERSAL STATUS SYSTEM ===

export enum ChunkStatus {
  // Execution States
  PENDING = "pending",          // Pending user approval
  RUNNING = "running",          // Currently executing  
  COMPLETED = "completed",      // Finished successfully
  FAILED = "failed",           // Encountered error
  CANCELLED = "cancelled",      // Cancelled before completion
  TIMEOUT = "timeout",          // Timed out
  QUEUED = "queued",            // Queued for execution
  SKIPPED = "skipped"          // Conditionally skipped
}

// === UNIVERSAL STAGE SYSTEM ===

export enum ChunkStage {
  START = "start",        // Begin any stage
  INPUT = "input",        // Input from user
  PROGRESS = "progress",  // Progress updates for any stage
  RESULT = "result",      // Streaming content during stage  
  CONTENT = "content",    // Content streaming (for tools that stream content)
  END = "end",            // Complete stage
  ERROR = "error"         // Errors in any stage or system
}

// === CALL TRACKING ===

export enum ExecutionType {
  AGENT = "agent",        // Agent execution (master or regular)
  SUB_AGENT = "sub_agent",  // Sub-agent execution
  TOOL = "tool"          // Tool execution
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