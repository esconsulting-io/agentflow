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
  
  // Visual Hints (semantic, not specific styling)
  icon_hint?: 'text' | 'document' | 'chart' | 'progress' | 'table' | 'form' | 'image' | 'link' | 'tool' | 'check' | 'error';
  priority?: 'low' | 'medium' | 'high';
  accent_color?: 'blue' | 'green' | 'red' | 'yellow' | 'purple' | 'gray';
  
  // Behavioral Configuration
  expandable?: boolean;     // Can user expand/collapse this component
  interactive?: boolean;    // Does this component accept user interaction
  collapsible?: boolean;    // Can this component be collapsed by default
  
  // Treatment for different states
  treatment?: 'default' | 'success' | 'error' | 'warning' | 'info';
  
  // Expandable Section Configuration
  expandable_sections?: {
    [sectionId: string]: {
      expandable: boolean;
      default_expanded: boolean;
    };
  };
  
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
 * Legacy compatibility type alias
 */
export type LegacyStreamChunk = StreamChunk; 