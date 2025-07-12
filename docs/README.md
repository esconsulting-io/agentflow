# AgentFlow Documentation

This directory contains comprehensive documentation for the AgentFlow AI agent framework.

## 📚 **Documentation Index**

### 🏗️ **Architecture & Design**
- **[DESIGN_REQUIREMENTS.md](./DESIGN_REQUIREMENTS.md)** - Core functional requirements, design philosophy, and system principles
- **[FRONTEND_OVERVIEW.md](./FRONTEND_OVERVIEW.md)** - Complete Vue.js frontend architecture and component system

### 🔮 **Planning & Roadmap**
- **[FUTURE_TODOS.md](./FUTURE_TODOS.md)** - Enhancement roadmap and unimplemented features with priorities and implementation details

### 🛠️ **Development Guidelines**
- **[PYTHON_BEST_PRACTICES.md](./PYTHON_BEST_PRACTICES.md)** - Comprehensive Python coding standards, patterns, and framework-specific guidelines

### 🐳 **Deployment & Operations**
- **[DOCKER_README.md](./DOCKER_README.md)** - Docker containerization guide and deployment instructions

## 🧪 **Testing Documentation**

The AgentFlow framework includes a comprehensive test suite that validates actual functionality:

### **Test Categories**
- **Production Readiness**: 7 critical checks ensuring framework is production-ready
- **Integration Tests**: Both mock and real OpenAI API integration validation  
- **API Tests**: Complete validation of all 38 REST endpoints
- **Core Framework**: Knowledge base, search, and framework component tests
- **End-to-End**: Complete workflow validation including search pipeline

### **Quick Test Commands**
```bash
# Production readiness check (recommended)
python3 tests/test_production_readiness.py

# Fast development feedback
python3 tests/test_integration_mock.py

# Complete test suite
python3 tests/run_tests.py --all
```

**Current Status**: ✅ All tests passing - Framework ready for production

See **[tests/README.md](../tests/README.md)** for complete testing documentation.

## 🎯 **Quick Start**

For new developers:
1. Start with **[DESIGN_REQUIREMENTS.md](./DESIGN_REQUIREMENTS.md)** to understand the system philosophy
2. Read **[FRONTEND_OVERVIEW.md](./FRONTEND_OVERVIEW.md)** for UI architecture  
3. Follow **[PYTHON_BEST_PRACTICES.md](./PYTHON_BEST_PRACTICES.md)** for coding standards
4. Run **`python3 tests/test_production_readiness.py`** to verify your environment
5. Check **[FUTURE_TODOS.md](./FUTURE_TODOS.md)** for enhancement opportunities

## 📋 **Documentation Standards**

All documentation in this directory follows these principles:
- **Current & Accurate**: Reflects actual implementation, not aspirational features
- **Comprehensive**: Covers both high-level concepts and implementation details  
- **Actionable**: Provides clear guidance for developers
- **Maintained**: Updated with major system changes
- **Tested**: Documentation examples are validated by the test suite

## 🔄 **Maintenance**

- **Regular Reviews**: Documentation reviewed after major feature additions
- **Accuracy Checks**: Implementation changes trigger documentation updates
- **Version Alignment**: Documentation versioned with codebase changes
- **Test Validation**: All code examples and commands are validated by tests

---

**Framework Status**: ✅ Production Ready  
**Last Updated**: Current  
**Test Coverage**: All core functionality validated 