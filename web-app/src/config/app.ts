// Application configuration - externalized from hardcoded values
export const APP_CONFIG = {
  // Chat interface configuration
  debounceMs: 0,
  minThinkingDuration: 100,
  maxBufferSize: 1000000,
  
  // Timing configurations  
  streamingTimeouts: {
    tool: 1800000, // 30 minutes for tool execution
    general: 30000  // 30 seconds for general operations
  },
  
  // Display configurations
  display: {
    autoScroll: true,
    maxDisplayHeight: 2000
  }
};

// Default suggestions for empty chat state
export const DEFAULT_SUGGESTIONS = [
  "What tools are available?",
  "Add two numbers using calculator", 
  "Help me understand your capabilities",
  "Show me some examples"
];

// Debug flags
export const DEBUG_FLAGS = {
  toolState: false,
  streaming: false,
  routingDecisions: false
}; 