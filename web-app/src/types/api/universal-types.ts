/**
 * Modern Universal Chunk System - Updated for New Event Structure
 * 
 * Provides a single, consolidated chunk structure for all streaming events.
 * Updated to match the new backend UniversalStageChunk structure exactly.
 */

// Removed import - no longer using UniversalStageType as stage names are dynamic

/**
 * Display Configuration Interface - Updated
 * 
 * Rich metadata from backend that controls how the frontend renders components.
 * Enables backend-driven dynamic component selection and behavior.
 */
export interface DisplayConfig {
  // Component Selection
  component_type: 'text' | 'json' | 'chart' | 'progress' | 'expandable' | 'table' | 'form' | 'image' | 'hyperlink';
  
  // Content Metadata
  title?: string;
  description?: string;
  icon?: string;
  
  // Visual Hints (semantic, not specific styling)
  icon_hint?: 'text' | 'document' | 'chart' | 'progress' | 'table' | 'form' | 'image' | 'link' | 'tool' | 'check' | 'error';
  accent_color?: 'blue' | 'green' | 'red' | 'yellow' | 'purple' | 'gray';
  
  // Behavioral Configuration
  expandable?: boolean;       // Can user expand/collapse this component
  start_expanded?: boolean;   // Should component start expanded
  show_header?: boolean;      // Should component show header
  interactive?: boolean;      // Does this component accept user interaction
  
  // Timeline Control
  show_in_timeline?: boolean;
  
  // Component-Specific Metadata
  metadata?: Record<string, any>;
}

/**
 * Universal Stream Chunk - MATCHES BACKEND UniversalStageChunk EXACTLY
 * 
 * This is the single, unified structure for all streaming events.
 * Backend and frontend now use identical format for maximum compatibility.
 */
export interface StreamChunk {
  // Required core fields
  conversation_id: string
  message_id: string
  call_id: string
  parent_call_id?: string
  root_call_id: string
  
  // Execution context
  execution: {
    type: 'agent' | 'sub_agent' | 'tool'
    name: string
    id: string
  }
  
  // Stage information
  stage: string
  status?: string
  
  // Content payload
  content?: {
    type?: string
    data?: any
  }
  
  // Display configuration
  display_config?: DisplayConfig
  
  // Timestamp
  timestamp: string
}

/**
 * Backend Icon Configuration
 * New backend-driven icon system that allows backend to specify exact icons
 */
export interface BackendIconSpec {
  name: string; // Icon name (e.g., "brain", "search", "document")
  variant?: 'outline' | 'solid'; // Visual style
  color?: string; // Color class or hex
  size?: string; // Size class or pixel value
} 