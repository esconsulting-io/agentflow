# Changelog

All notable changes to the AgentFlow project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **Production-Grade Tool Sharing Architecture (January 2025)**
  - Global Tool Registry with shared instances across all agents
  - Zero duplicate tool instances - tools with same name share identical UUID
  - Automatic agent discovery via @sub_agent decorator
  - Agent-targeted tools using agent="AgentName" parameter
  - Thread-safe registry operations with proper locking
  - Eliminated "Skipping duplicate tool" log noise
  - 100% test coverage with 76/76 core tests + 7/7 Salesforce integration tests passing
  - Memory optimization through shared tool instances
  - Production-ready AWS deployment verified

- **Automatic Tool Discovery System (January 2025)**
  - Fully automatic tool registration via @tool decorators
  - Eliminated manual import requirements in __init__.py files
  - Zero-maintenance tool development workflow
  - Comprehensive module scanning during startup
  - Developer-friendly tool creation with single decorator

- **Enhanced Weather Tool System (January 2025)**
  - Split weather functionality into get_current_weather() and get_weather_forecast()
  - Added 5-day/3-hour forecast capabilities with daily summaries
  - Improved LLM parameter guidance for location formatting
  - Better error handling and structured response format
  - Support for both current conditions and extended forecasts

- **File Attachment Endpoints (January 2025)** 
  - Added GET /agents/{id}/attachments/{file_id}/content for full file preview
  - Added GET /agents/{id}/attachments/{file_id}/download for file downloads
  - Enhanced DocumentViewerModal with attachment support
  - Fixed timing issues in frontend file preview workflow
  - Complete file upload, list, preview, and download functionality

### Enhanced
- **Modernized Agent Registry System (January 2025)**
  - Replaced old name-based agent_registry with UUID-based AgentRegistry class  
  - Eliminated backwards compatibility code and legacy bloat
  - Simplified startup process with 50%+ complexity reduction
  - Cleaner codebase with single registry system
  - Improved reliability and maintainability

- **Enhanced Memory Management System (December 2024)**
  - Token-based memory limits for precise conversation management
  - LLM-based conversation summarization with OpenAI integration
  - Smart context preservation for tool calls and recent turns
  - Async support for modern Python async/await patterns
  - Hybrid memory strategies supporting multiple approaches
  - Comprehensive test coverage (26 mock tests + 22 real tests)
  - 100% backward compatibility with existing code

- **Enhanced Testing Infrastructure (December 2024)**
  - Comprehensive test runner with detailed failure reporting
  - Individual test rerun capability for faster debugging
  - Test isolation and automatic cleanup to prevent interference
  - Unique identifier generation to avoid naming conflicts
  - Enhanced error reporting with exact failure locations
  - Performance metrics and timing information
  - Automatic rerun instructions for failed tests

### Enhanced
- **Test Suite Improvements**
  - Enhanced memory management tests with real OpenAI API validation
  - Comprehensive validation of response quality and function calling accuracy
  - Performance validation for memory operations
  - Context-aware error detection and categorization
  - Fixed test isolation issues across all test categories
  - Improved API endpoint test reliability
  - Added comprehensive cleanup logic to all integration tests

### Fixed
- **Registry System Migration Issues (January 2025)**
  - Fixed ImportError in test fixtures for old agent_registry
  - Updated retrieval tool to use direct KnowledgeBase.list() access
  - Resolved startup errors from missing manual tool imports
  - Fixed 8 test errors and 4 test failures (now 74/74 tests passing)
  - Eliminated "OLD registry temporarily" warnings

- **Test Reliability Issues**
  - Resolved agent name conflicts in API schema validation tests
  - Fixed test interference between production, mock, OpenAI, and Salesforce tests
  - Corrected service registry contamination across test runs
  - Enabled `max_tokens` support in default LLM configuration
  - Improved test runner timeout handling and error reporting

### Breaking Changes
- **Tool Development Workflow (January 2025)**
  - REMOVED: Manual import requirements in tools/__init__.py files
  - REMOVED: __all__ export lists maintenance
  - REMOVED: Old name-based agent_registry (framework.registry.agent_registry)
  - CHANGED: Tools now discovered automatically via @tool decorators
  - CHANGED: Weather tool split into get_current_weather() and get_weather_forecast()
  
  **Migration Guide for Developers:**
  - Old tool imports in __init__.py files are no longer needed
  - All tools are now discovered automatically during startup
  - No changes needed to existing @tool decorated functions
  - Update any direct agent_registry imports to use new AgentRegistry class

### Documentation
- Updated README.md with enhanced memory management features
- Updated DESIGN_REQUIREMENTS.md to reflect implemented memory system
- Updated FUTURE_TODOS.md to show memory system completion status
- Enhanced tests/README.md with comprehensive testing documentation
- Added detailed test runner usage examples and debugging guides
- Documented test isolation best practices and cleanup requirements

## [Previous Releases]

### Core Framework
- Modular AI agent framework with specialized capabilities
- Extensible tool system with decorator-based registration
- Advanced streaming via Server-Sent Events (SSE)
- Knowledge base integration with semantic search
- Modern Vue.js frontend with real-time timeline visualization
- Robust architecture with comprehensive error handling
- Structured logging with automatic context injection

---

*For detailed information about any release, please refer to the Git commit history and pull request descriptions.* 