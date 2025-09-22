# 🚀 Knowledge Framework Development Guide

This guide establishes the development practices and quality standards for the Knowledge Framework. Following these practices prevents issues like the provenance discrepancy and ensures robust, maintainable code.

## 🎯 Core Principles

### **Data Flow First**
Always understand how data flows through the system before writing code. Never assume data structures - **inspect and verify**.

### **Integration Testing Required**
Unit tests alone are insufficient. **Every feature must have integration tests** that verify complete data pipelines.

### **Contract Verification Mandatory**
Components must meet their **data contracts**. Use the contract verifier to ensure compatibility.

### **Real Data Only**
Test with **actual data structures** from the pipeline, not synthetic examples.

## 📋 Development Workflow

### **Phase 1: Pre-Implementation Planning** 🔍

**Complete ALL items before writing code:**

#### **Data Structure Inspection** (Required)
```bash
# Inspect component outputs
cd agentflow/framework/knowledge
python tools/data_inspector.py --component metadata_extractor --content "# Test\n\nContent"
python tools/data_inspector.py --component chunker --strategy markdown --input "content"
```

**Verify:**
- [ ] What data structure does each component actually produce?
- [ ] Are headers really a `List[str]` or something else?
- [ ] Do chunking strategies provide the expected metadata?

#### **Integration Point Mapping** (Required)
```bash
# Test component interactions
python tools/contract_verifier.py --between metadata_extractor chunker
```

**Document:**
- [ ] Which components touch this feature?
- [ ] What data contracts exist between them?
- [ ] What happens when data doesn't match expectations?

#### **Data Flow Tracing** (Required)
```bash
# Run pipeline inspection
python tools/pipeline_tester.py --strategy markdown --document test.md
```

**Map the complete flow:**
```
User Input → Metadata Extraction → Chunking → Vectorization → Search → Response
     ↓              ↓                  ↓          ↓            ↓          ↓
  Raw Text    DocumentMetadata    EnhancedDoc  Embeddings   Results   Document[]
```

### **Phase 2: Implementation** ⚙️

#### **Contract Compliance** (Required)
```python
# Verify your code meets contracts
from tools.contract_verifier import ContractVerifier
verifier = ContractVerifier()
result = verifier.verify_contract('your_component')
assert result['status'] == 'PASS'
```

#### **Type Safety Checks** (Required)
```python
# Handle both dict and object metadata
def safe_metadata_access(metadata, field):
    if isinstance(metadata, dict):
        return metadata.get(field)
    else:
        return getattr(metadata, field, None)
```

#### **Integration Testing** (Required)
```python
# Test complete data flow
async def test_feature_integration():
    # Setup: Create real data
    content = "# Real Header\n\nContent here."

    # Process: Complete pipeline
    metadata = await metadata_extractor.extract_metadata("test.md", content)
    chunks = await chunker.chunk_text_with_metadata(content, metadata={'source': 'test'})

    # Verify: End-to-end correctness
    assert len(chunks) > 0
    for chunk in chunks:
        assert_basic_metadata(chunk)
```

### **Phase 3: Post-Implementation Verification** ✅

#### **Comprehensive Testing** (Required)
```bash
# Run full integration test suite
python tools/integration_test_runner.py --all
```

#### **Regression Prevention** (Required)
```bash
# Run existing tests to ensure no breakage
python -m pytest tests/core/test_knowledge_integration.py -v
```

#### **Documentation Update** (Required)
Update the README.md with:
- [ ] New data flows
- [ ] Updated contracts
- [ ] Integration test examples

## 🛠️ Quality Assurance Tools

### **Automated Contract Verification**
```bash
# Verify all contracts
python tools/contract_verifier.py --all

# Expected output:
# ✅ metadata_extractor: PASS
# ✅ chunking_strategies: PASS
# ✅ vector_databases: PASS
```

### **Pipeline Integration Testing**
```bash
# Test complete pipelines
python tools/pipeline_tester.py --all

# Expected: Success rate > 95%
```

### **Data Structure Inspection**
```bash
# Inspect any component
python tools/data_inspector.py --component [name] --input [data]
```

## 🚨 Red Flags & Stop Signs

### **Immediate Stop: Data Assumptions** ❌
```python
# 🚨 NEVER DO THIS
headers = metadata.headers
for header in headers:
    position = header.position  # AttributeError waiting to happen

# ✅ DO THIS INSTEAD
headers = metadata.headers  # Inspect first: what is this actually?
print(type(headers), headers[:3])  # Verify it's List[str]
for header in headers:  # Process as strings
    if header.startswith('##'):
        # Handle subsection
```

### **Immediate Stop: Missing Integration Tests** ❌
```python
# 🚨 NEVER DO THIS
def test_my_feature():
    # Only tests component in isolation
    result = my_component.process(input)
    assert result is not None

# ✅ DO THIS INSTEAD
async def test_my_feature_integration():
    # Test complete pipeline
    kb = KnowledgeBase(...)
    await kb.initialize()

    # Add real document
    results = await kb.search("query")

    # Verify end-to-end
    assert len(results) > 0
    for doc in results:
        assert_required_metadata(doc)
```

### **Immediate Stop: Synthetic Data Only** ❌
```python
# 🚨 NEVER DO THIS
def test_with_fake_data():
    fake_metadata = {'headers': [{'text': 'Intro', 'level': 1}]}  # Doesn't exist!

# ✅ DO THIS INSTEAD
async def test_with_real_data():
    real_metadata = await metadata_extractor.extract_metadata("real.md", content)
    # Use actual data structure
```

## 📚 Component Data Contracts

### **Metadata Extractor Contract**
```python
Input: (file_path: str, content: str)
Output: DocumentMetadata {
    headers: List[str],        # FLAT LIST: ["# Intro", "## Section"]
    title: str | None,
    author: str | None,
    file_size: int,
    mime_type: str
}
```

### **Chunking Strategy Contract**
```python
Input: (text: str, metadata: Dict[str, Any])
Output: List[EnhancedDocument] with required fields:
    chunk_position: int,       # Start position in original text
    chunk_length: int,         # Length of chunk
    prev_chunk_id: str | None, # Previous chunk in sequence
    next_chunk_id: str | None  # Next chunk in sequence
```

### **Vector Database Contract**
```python
Input: (documents: List[Document], embeddings: List[List[float]])
Output: List[Document] with preserved metadata + score field
```

## 🔧 Common Patterns & Solutions

### **Safe Metadata Access**
```python
def get_metadata_field(metadata, field_name, default=None):
    """Safely access metadata fields regardless of type."""
    if isinstance(metadata, dict):
        return metadata.get(field_name, default)
    else:
        return getattr(metadata, field_name, default)

def set_metadata_field(metadata, field_name, value):
    """Safely set metadata fields regardless of type."""
    if isinstance(metadata, dict):
        metadata[field_name] = value
    else:
        setattr(metadata, field_name, value)
```

### **Contract Verification Template**
```python
def verify_component_contract(component_func, test_data, expected_output_type):
    """Template for verifying component contracts."""
    result = component_func(test_data)

    # Type checking
    assert isinstance(result, expected_output_type)

    # Required field checking
    if hasattr(result, '__dict__'):
        required_fields = ['field1', 'field2']
        for field in required_fields:
            assert hasattr(result, field), f"Missing {field}"

    return True
```

### **Integration Test Template**
```python
@pytest.mark.asyncio
async def test_feature_integration():
    """Template for integration tests."""

    # Setup: Create realistic test data
    test_content = "# Real Header\n\nActual content here.\n\n## Subsection\n\nMore content."
    test_metadata = await metadata_extractor.extract_metadata("test.md", test_content)

    # Execute: Test complete feature
    kb = KnowledgeBase(chunking_strategy="markdown")
    await kb.initialize()

    # Simulate document addition and search
    results = await kb.search("content")

    # Verify: Check end-to-end correctness
    assert len(results) > 0
    for doc in results:
        # Verify metadata preservation
        assert hasattr(doc, 'metadata')
        assert_basic_chunk_metadata(doc)

        # Verify content relevance
        assert "content" in doc.content.lower()
```

## 🚦 Development Checklists

### **Pre-Commit Checklist** (Required)
- [ ] **Data Inspection**: Verified actual data structures from all dependencies
- [ ] **Integration Tests**: Added tests covering complete data pipelines
- [ ] **Contract Verification**: Confirmed component contracts are met
- [ ] **Documentation**: Updated README with new data flows and contracts
- [ ] **Regression Tests**: All existing tests still pass

### **Code Review Checklist** (Required)
- [ ] **Data Flow**: Reviewer can trace data from source to output
- [ ] **Integration Coverage**: Tests cover component interactions
- [ ] **Contract Compliance**: Code meets documented contracts
- [ ] **Error Handling**: Handles missing/invalid data gracefully
- [ ] **Documentation**: Code changes are documented

### **Release Checklist** (Required)
- [ ] **Integration Test Suite**: Complete suite passes (>95% success)
- [ ] **Contract Verification**: All contracts verified
- [ ] **Performance Benchmarks**: No regressions in performance
- [ ] **Documentation**: README reflects current implementation
- [ ] **Backward Compatibility**: No breaking changes without migration

## 📞 Getting Help

### **When You're Stuck**
1. **Run Data Inspection**: Use `data_inspector.py` to understand actual data structures
2. **Check Contracts**: Use `contract_verifier.py` to verify component compatibility
3. **Test Integration**: Use `pipeline_tester.py` to test complete flows
4. **Review Documentation**: Check `REVIEW_FRAMEWORK.md` for detailed examples

### **Common Issues & Solutions**

#### **Issue: "AttributeError: 'X' object has no attribute 'Y'"**
**Cause**: Assuming data structure has fields that don't exist
**Solution**: Inspect actual data with `data_inspector.py` first

#### **Issue: "TypeError: expected dict, got DocumentMetadata"**
**Cause**: Not handling both dict and object metadata types
**Solution**: Use safe access patterns from this guide

#### **Issue: Tests pass individually but fail together**
**Cause**: Components work in isolation but not together
**Solution**: Add integration tests with `pipeline_tester.py`

#### **Issue: "Contract violation" errors**
**Cause**: Component output doesn't match expected contract
**Solution**: Update component or contract documentation

## 🎯 Success Metrics

### **Code Quality**
- **100% Contract Compliance**: All components meet their contracts
- **95%+ Integration Test Coverage**: Complete pipeline testing
- **Zero Data Assumption Errors**: All data structures verified
- **Complete Documentation**: README reflects actual implementation

### **Development Velocity**
- **Prevents Regressions**: Integration tests catch issues early
- **Faster Debugging**: Data inspection tools identify root causes quickly
- **Consistent Patterns**: Standardized approaches reduce cognitive load
- **Knowledge Sharing**: Documentation prevents repeated mistakes

### **Team Effectiveness**
- **Shared Understanding**: Common practices ensure consistent quality
- **Faster Reviews**: Checklists and tools standardize evaluation
- **Reduced Bugs**: Proactive testing prevents issues in production
- **Easier Onboarding**: Clear guidelines for new team members

---

**Remember**: The provenance discrepancy happened because we assumed data structures without verification. These practices ensure it never happens again. **Data Flow First. Integration Always. Contracts Required.**
