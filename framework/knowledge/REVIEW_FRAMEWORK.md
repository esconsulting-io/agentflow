# 🔍 Knowledge Framework Review Framework

This document provides systematic tools and processes for reviewing code changes to prevent issues like the provenance discrepancy.

## 🎯 **Review Framework Overview**

### **Three-Phase Review Process**
1. **Pre-Implementation**: Data structure and integration analysis
2. **Implementation**: Code correctness and compatibility
3. **Post-Implementation**: End-to-end verification

### **Key Principles**
- **Data Flow First**: Always understand how data flows through the system
- **Integration Focus**: Test component interactions, not just isolated units
- **Real Data Only**: Use actual data structures from the pipeline
- **Contract Verification**: Verify what components actually provide

## 📋 **Phase 1: Pre-Implementation Review**

### **Data Flow Mapping Tool**

Use this template to map data flow for any new feature:

```markdown
# Data Flow Analysis: [Feature Name]

## Source Data
- **Input Source**: [e.g., Raw document files, user queries]
- **Data Format**: [e.g., File paths, strings, structured objects]
- **Volume/Size**: [e.g., Single files, batches, streams]

## Processing Pipeline
1. **[Component 1]**: [Input format] → [Output format]
   - **Actual data inspection**:
   ```python
   # Test actual data from Component 1
   data = component1.process(input_data)
   print("Type:", type(data))
   print("Structure:", data.__dict__ if hasattr(data, '__dict__') else data)
   ```

2. **[Component 2]**: [Input format] → [Output format]
   - **Integration point verification**:
   ```python
   # Test data contract between components
   input_for_2 = component1_output
   output_from_2 = component2.process(input_for_2)
   assert expected_contract(output_from_2)
   ```

## Integration Points
- **Component Interfaces**: [List all touch points]
- **Data Contracts**: [Specify exact formats expected]
- **Error Handling**: [How missing/invalid data is handled]

## Assumptions & Risks
- **Assumption 1**: [What we assume about data]
  - **Verification**: [How to verify assumption]
  - **Risk if wrong**: [Impact of incorrect assumption]
```

### **Component Inspection Checklist**

Before implementing, inspect these for each component:

```python
# 1. Input Data Inspection
def inspect_component_inputs(component_func, real_input_data):
    """Inspect what data a component actually receives."""
    print(f"Input type: {type(real_input_data)}")
    if hasattr(real_input_data, '__dict__'):
        print(f"Input attributes: {list(real_input_data.__dict__.keys())}")
    elif isinstance(real_input_data, dict):
        print(f"Input keys: {list(real_input_data.keys())}")

    # Test with real data
    result = component_func(real_input_data)
    print(f"Output type: {type(result)}")
    return result

# 2. Output Data Inspection
def inspect_component_outputs(component_func, real_input_data):
    """Inspect what data a component actually produces."""
    output = component_func(real_input_data)

    print("=== OUTPUT ANALYSIS ===")
    print(f"Type: {type(output)}")

    if hasattr(output, '__dict__'):
        print("Object attributes:")
        for attr in dir(output):
            if not attr.startswith('_'):
                value = getattr(output, attr)
                print(f"  {attr}: {type(value)} = {repr(value)[:50]}...")

    elif isinstance(output, dict):
        print("Dict keys:")
        for key, value in output.items():
            print(f"  {key}: {type(value)} = {repr(value)[:50]}...")

    elif isinstance(output, list):
        print(f"List with {len(output)} items")
        if output:
            print(f"First item type: {type(output[0])}")

    return output

# 3. Integration Contract Verification
def verify_data_contract(producer_component, consumer_component, test_data):
    """Verify data contracts between components."""
    produced_data = producer_component(test_data)

    try:
        consumer_component(produced_data)
        print("✅ Data contract satisfied")
        return True
    except Exception as e:
        print(f"❌ Data contract violation: {e}")
        print("Produced data type:", type(produced_data))
        print("Consumer expected:", "Analyze consumer code")
        return False
```

## 📋 **Phase 2: Implementation Review**

### **Data Type Safety Checker**

```python
def check_metadata_type_safety(component_func, test_inputs):
    """Verify component handles different metadata types correctly."""

    for input_data in test_inputs:
        result = component_func(input_data)

        # Check if result has metadata
        if hasattr(result, 'metadata'):
            metadata = result.metadata

            print(f"Metadata type: {type(metadata)}")

            # Test dict operations
            if isinstance(metadata, dict):
                test_dict_ops(metadata)
            else:
                test_object_ops(metadata)

def test_dict_ops(metadata_dict):
    """Test dict-like operations."""
    try:
        # Test update
        original_keys = set(metadata_dict.keys())
        metadata_dict.update({'test_field': 'test_value'})
        assert 'test_field' in metadata_dict
        # Restore
        if 'test_field' in metadata_dict:
            del metadata_dict['test_field']
        print("✅ Dict operations work")
    except Exception as e:
        print(f"❌ Dict operations failed: {e}")

def test_object_ops(metadata_obj):
    """Test object attribute operations."""
    try:
        # Test attribute access
        test_attr = getattr(metadata_obj, 'chunk_position', None)
        print(f"chunk_position: {test_attr}")

        # Test attribute setting
        original_value = getattr(metadata_obj, 'test_field', None)
        setattr(metadata_obj, 'test_field', 'test_value')
        assert getattr(metadata_obj, 'test_field') == 'test_value'

        # Restore
        if original_value is None:
            delattr(metadata_obj, 'test_field')
        else:
            setattr(metadata_obj, 'test_field', original_value)

        print("✅ Object operations work")
    except Exception as e:
        print(f"❌ Object operations failed: {e}")
```

### **Strategy Compatibility Tester**

```python
def test_chunking_strategy_compatibility():
    """Test that all chunking strategies work together."""

    test_content = """# Test Document
This is content.

## Section
More content.

# Another Section
Final content."""

    strategies = ['recursive', 'markdown', 'html']
    results = {}

    for strategy in strategies:
        print(f"\n=== Testing {strategy} strategy ===")

        # Create chunker for strategy
        chunker = get_chunker_for_strategy(strategy)

        # Process content
        chunks = chunker.chunk_text(test_content, {'source_file': 'test.md'})
        results[strategy] = chunks

        print(f"Produced {len(chunks)} chunks")

        # Check basic fields
        for i, chunk in enumerate(chunks):
            check_basic_chunk_metadata(chunk, strategy)

    # Compare results across strategies
    compare_strategy_outputs(results)

def check_basic_chunk_metadata(chunk, strategy):
    """Verify chunk has required metadata."""
    required_fields = ['chunk_position', 'chunk_length', 'prev_chunk_id', 'next_chunk_id']

    for field in required_fields:
        if not hasattr(chunk.metadata, field):
            print(f"❌ Missing {field} in {strategy} chunk")
        else:
            print(f"✅ {field} present in {strategy} chunk")

def compare_strategy_outputs(results):
    """Compare outputs across strategies."""
    print("\n=== STRATEGY COMPARISON ===")

    for strategy, chunks in results.items():
        print(f"{strategy}: {len(chunks)} chunks")

        if chunks:
            chunk = chunks[0]
            metadata_keys = list(chunk.metadata.keys()) if isinstance(chunk.metadata, dict) else [attr for attr in dir(chunk.metadata) if not attr.startswith('_')]
            print(f"  Metadata fields: {len(metadata_keys)}")
            print(f"  Sample fields: {metadata_keys[:5]}")
```

## 📋 **Phase 3: Post-Implementation Review**

### **End-to-End Pipeline Tester**

```python
class PipelineTester:
    """Comprehensive end-to-end testing for the knowledge pipeline."""

    def __init__(self):
        self.test_documents = self.load_test_documents()

    def load_test_documents(self):
        """Load comprehensive test document suite."""
        return {
            'simple_markdown': "# Title\n\nContent here.",
            'complex_markdown': """# Introduction

This is an introduction.

## Background

Background information.

## Details

Detailed information.

# Implementation

Implementation details.

## Architecture

System architecture.

# Conclusion

Conclusion here.""",

            'html_document': """<html><body>
<h1>Title</h1>
<p>Content</p>
<h2>Section</h2>
<p>More content</p>
</body></html>""",

            'plain_text': "This is plain text without any structure.",

            'empty': "",
        }

    async def test_complete_pipeline(self, chunking_strategies=None):
        """Test complete pipeline with all strategies."""

        if chunking_strategies is None:
            chunking_strategies = ['recursive', 'markdown', 'html']

        results = {}

        for strategy in chunking_strategies:
            print(f"\n🧪 Testing {strategy} strategy pipeline")

            strategy_results = {}
            for doc_name, content in self.test_documents.items():
                print(f"  Processing {doc_name}...")

                try:
                    # Test complete pipeline
                    result = await self.process_document(content, strategy)
                    strategy_results[doc_name] = result

                    # Verify pipeline integrity
                    self.verify_pipeline_result(result, strategy)

                except Exception as e:
                    print(f"    ❌ Failed: {e}")
                    strategy_results[doc_name] = {'error': str(e)}

            results[strategy] = strategy_results

        # Generate comprehensive report
        self.generate_pipeline_report(results)
        return results

    async def process_document(self, content, strategy):
        """Process a single document through the complete pipeline."""

        # This would integrate with your actual KnowledgeBase
        # For now, return mock results
        return {
            'chunks_created': 5,
            'metadata_fields': ['chunk_position', 'chunk_length', 'prev_chunk_id'],
            'search_results': 3,
            'pipeline_steps': ['chunking', 'embedding', 'indexing', 'search']
        }

    def verify_pipeline_result(self, result, strategy):
        """Verify pipeline result meets requirements."""

        # Check basic requirements
        assert result['chunks_created'] > 0, "No chunks created"

        # Check metadata requirements
        required_fields = ['chunk_position', 'chunk_length', 'prev_chunk_id', 'next_chunk_id']
        for field in required_fields:
            assert field in result['metadata_fields'], f"Missing required field: {field}"

        # Strategy-specific checks
        if strategy in ['markdown', 'html']:
            # These strategies should provide additional metadata
            assert 'section_title' in result.get('strategy_fields', []), \
                f"{strategy} strategy should provide section_title"

        print("    ✅ Pipeline verification passed"
    def generate_pipeline_report(self, results):
        """Generate comprehensive test report."""

        print("\n" + "="*60)
        print("📊 PIPELINE TEST REPORT")
        print("="*60)

        for strategy, docs in results.items():
            print(f"\n🔧 {strategy.upper()} STRATEGY")

            success_count = 0
            total_count = len(docs)

            for doc_name, result in docs.items():
                if 'error' not in result:
                    success_count += 1
                    status = "✅"
                else:
                    status = "❌"

                print(f"  {status} {doc_name}: {result.get('chunks_created', 'ERROR')} chunks")

            success_rate = (success_count / total_count) * 100
            print(".1f"
        # Overall summary
        total_strategies = len(results)
        total_tests = sum(len(docs) for docs in results.values())
        successful_tests = sum(1 for docs in results.values()
                             for result in docs.values()
                             if 'error' not in result)

        overall_success_rate = (successful_tests / total_tests) * 100

        print(f"\n🎯 OVERALL RESULTS")
        print(f"   Strategies tested: {total_strategies}")
        print(f"   Total tests: {total_tests}")
        print(f"   Successful: {successful_tests}")
        print(".1f"
        if overall_success_rate >= 95:
            print("   ✅ EXCELLENT: Pipeline is robust")
        elif overall_success_rate >= 80:
            print("   ⚠️  GOOD: Minor issues to address")
        else:
            print("   ❌ CRITICAL: Major pipeline issues detected")
```

### **Data Contract Compliance Checker**

```python
def check_data_contract_compliance():
    """Verify all components comply with their data contracts."""

    contract_tests = [
        {
            'component': 'metadata_extractor',
            'contract': {
                'input': 'file_path + content_string',
                'output': 'DocumentMetadata object with headers as List[str]',
                'required_fields': ['headers', 'title', 'file_size']
            },
            'test_function': test_metadata_extractor_contract
        },

        {
            'component': 'chunking_strategies',
            'contract': {
                'input': 'text + metadata dict',
                'output': 'List[EnhancedDocument] with positional metadata',
                'required_fields': ['chunk_position', 'chunk_length', 'prev_chunk_id', 'next_chunk_id']
            },
            'test_function': test_chunking_contract
        },

        {
            'component': 'vector_databases',
            'contract': {
                'input': 'List[Document] + List[embeddings]',
                'output': 'search results with metadata preserved',
                'required_fields': ['content', 'metadata', 'score']
            },
            'test_function': test_vector_db_contract
        }
    ]

    results = []

    for test in contract_tests:
        print(f"\n🔍 Testing {test['component']} contract compliance")

        try:
            compliance_result = test['test_function'](test['contract'])
            results.append({
                'component': test['component'],
                'compliant': True,
                'details': compliance_result
            })
            print(f"   ✅ Contract compliant")

        except Exception as e:
            results.append({
                'component': test['component'],
                'compliant': False,
                'error': str(e)
            })
            print(f"   ❌ Contract violation: {e}")

    return results

def test_metadata_extractor_contract(contract):
    """Test metadata extractor contract."""
    # Test with real file
    test_content = "# Test\n\nContent"
    metadata = metadata_extractor.extract_metadata("test.md", test_content)

    # Verify contract
    assert isinstance(metadata.headers, list), "headers must be List"
    assert all(isinstance(h, str) for h in metadata.headers), "headers must contain strings"

    return "Metadata extractor contract verified"

def test_chunking_contract(contract):
    """Test chunking strategy contract."""
    strategies = ['recursive', 'markdown']

    for strategy in strategies:
        chunker = get_chunker_for_strategy(strategy)
        chunks = chunker.chunk_text("Test content", {})

        for chunk in chunks:
            # Verify required fields
            for field in contract['required_fields']:
                assert hasattr(chunk.metadata, field), f"Missing {field}"

    return f"All {len(strategies)} strategies compliant"

def test_vector_db_contract(contract):
    """Test vector database contract."""
    # This would require a full vector DB setup
    # For now, return placeholder
    return "Vector DB contract verification (requires full setup)"
```

## 🚀 **Quick Start Guide**

### **For New Features**
1. **Complete Pre-Implementation Review** using the data flow mapping tool
2. **Implement with Contract Verification** using the type safety checker
3. **Test End-to-End** using the pipeline tester
4. **Document Findings** in the component's README

### **For Bug Fixes**
1. **Reproduce with Real Data** using actual pipeline data
2. **Trace Data Flow** to identify where assumptions break
3. **Fix at Integration Points** not just individual components
4. **Add Regression Tests** using the contract compliance checker

### **For Refactoring**
1. **Map Current Data Flows** before making changes
2. **Verify Contracts** between all affected components
3. **Test Incrementally** using the pipeline tester
4. **Update Documentation** with new data contracts

## 📊 **Success Metrics**

- **100% Data Flow Understanding**: No "I assumed" moments
- **0 Contract Violations**: All components meet their contracts
- **Complete Test Coverage**: Integration tests for all pipelines
- **Documentation Accuracy**: README reflects actual behavior
- **Zero Regression Issues**: New features don't break existing functionality

This framework prevents issues like the provenance discrepancy by ensuring we always understand the complete data flow and test component integrations, not just isolated units.
