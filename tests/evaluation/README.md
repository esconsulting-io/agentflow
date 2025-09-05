# RAG Evaluation Framework

A comprehensive evaluation system for Retrieval-Augmented Generation (RAG) systems, following industry best practices and supporting the Google FRAMES benchmark.

## Overview

This evaluation framework provides:

- **Comprehensive Metrics**: Both traditional NLP metrics and modern LLM-based evaluation
- **FRAMES Benchmark Support**: Full integration with the challenging Google FRAMES dataset
- **Community Comparison**: Benchmark your results against published baselines  
- **Modular Design**: Easy to extend and integrate with existing systems
- **Production Ready**: Designed for continuous evaluation and monitoring

## Key Features

### 📊 Evaluation Dimensions

**Retrieval Quality**
- Context Relevance: How well retrieved docs match the query
- Context Sufficiency: Whether context contains enough information
- Precision@K and Recall@K: Standard retrieval metrics

**Generation Quality**  
- Answer Correctness: Factual accuracy vs gold standard
- Answer Faithfulness: Consistency with retrieved context
- Answer Relevance: Addresses the original query
- Hallucination Detection: Identifies unsupported claims

**End-to-End Performance**
- Exact Match and F1 scores
- Semantic similarity measures
- BLEU and ROUGE scores
- Overall system accuracy

### 🎯 FRAMES Benchmark

The Google FRAMES benchmark is a challenging dataset with:
- 824 multi-hop questions requiring 2-15 Wikipedia articles
- Complex reasoning types: numerical, tabular, temporal, constraints
- Published baselines for comparison:
  - Naive prompting: 40.8%
  - BM25 retrieval: 47.4%  
  - Oracle retrieval: 72.9%
  - Multi-step retrieval: 66.0%

## Installation

The evaluation framework is integrated into the agentflow testing suite:

```bash
cd agentflow/tests/evaluation
pip install nltk rouge-score scipy  # Optional dependencies for advanced metrics
```

## Quick Start

### 1. Official FRAMES Benchmark (Recommended)

For **scientifically valid results** that are directly comparable to published research:

```bash
# Step 1: Download the official Wikipedia corpus (one-time setup)
python tests/evaluation/frames_knowledge_builder.py --create-kb

# Step 2: Run the official FRAMES benchmark
python tests/evaluation/run_official_frames_benchmark.py --max-questions 20
```

This uses the **exact same 2,507 Wikipedia articles** that the original FRAMES paper used, ensuring fair comparison against published baselines.

### 2. Basic Custom Evaluation

```python
from tests.evaluation.rag_evaluator import RAGEvaluator

# Initialize evaluator
evaluator = RAGEvaluator(
    evaluation_model="openai/gpt-4o-mini",  # Cost-effective
    enable_llm_evaluation=True
)

# Evaluate a single question
result = await evaluator.evaluate_single_question(
    question_id="1",
    question="What is machine learning?",
    gold_answer="Machine learning is artificial intelligence",
    reasoning_types=["Multiple constraints"],
    wiki_links=["https://en.wikipedia.org/wiki/Machine_learning"]
)

print(f"Answer Correctness: {result.answer_correctness:.2f}")
print(f"Context Relevance: {result.context_relevance:.2f}")
```

### 3. Command Line Usage

```bash
# Official FRAMES evaluation (recommended)
python run_official_frames_benchmark.py

# Quick test with first 20 questions
python run_official_frames_benchmark.py --max-questions 20

# Custom evaluation with your own KBs
python run_frames_benchmark.py --max-questions 50

# Filter by reasoning type
python run_frames_benchmark.py --reasoning-types "Numerical reasoning" "Temporal reasoning"

# Create sample search config
python run_frames_benchmark.py create-config
```

### 4. Wikipedia Corpus Management

```bash
# Download official FRAMES Wikipedia corpus (~2,507 articles)
python frames_knowledge_builder.py --create-kb

# Download just a sample for testing
python frames_knowledge_builder.py --max-articles 100 --create-kb

# Check corpus status
ls frames_wikipedia_corpus/text_corpus/
```

## Configuration

### Search Configuration

Optimize retrieval performance by configuring search parameters:

```json
{
  "top_k": 15,
  "search_type": "hybrid",
  "similarity_threshold": 0.25,
  "enable_query_rewrite": true,
  "enable_query_expansion": true,
  "enable_hyde": true,
  "enable_surrounding_chunks": true,
  "neighboring_chunks_count": 2,
  "dynamic_threshold_percentile": 75.0,
  "mmr_lambda": 0.7
}
```

### Evaluation Configuration

```python
evaluator = RAGEvaluator(
    evaluation_model="openai/gpt-4",           # LLM for evaluation
    enable_llm_evaluation=True,               # Use LLM for nuanced metrics
    enable_traditional_metrics=True           # Include BLEU, ROUGE, etc.
)
```

## Metrics Reference

### Core Metrics

| Metric | Range | Description |
|--------|-------|-------------|
| Context Relevance | 0-1 | How well retrieved docs match query |
| Context Sufficiency | 0-1 | Whether context contains enough info |
| Answer Correctness | 0-1 | Factual accuracy vs gold standard |
| Answer Faithfulness | 0-1 | Consistency with retrieved context |
| Exact Match | 0/1 | Exact string match with gold answer |
| F1 Score | 0-1 | Harmonic mean of precision/recall |
| Semantic Similarity | 0-1 | Token/meaning overlap |
| Hallucination Rate | 0-1 | Fraction of unsupported responses |

### Advanced Metrics (Optional)

- **BLEU-1/4**: Translation-quality inspired metrics
- **ROUGE-1/2/L**: Summarization-quality metrics  
- **BERTScore**: Embedding-based semantic similarity
- **Statistical Significance**: T-tests and effect sizes

## Benchmark Results Interpretation

### Performance Levels

- **🔥 Excellent**: >10% above baseline (65%+ on FRAMES)
- **⭐ Very Good**: 5-10% above baseline (60-65%)
- **✅ Good**: 0-5% above baseline (55-60%)
- **⚠️ Fair**: 0-5% below baseline (50-55%)
- **❌ Needs Improvement**: >5% below baseline (<50%)

### Baseline Comparisons (FRAMES)

Your results are automatically compared to published baselines:

```
📊 FRAMES Benchmark Comparison:
🔥 Multi-step Retrieval:
   Baseline: 66.0%
   Our Score: 72.0%
   Difference: +6.0%
   Improvement: +9.1%
```

## Optimization Recommendations

The framework provides actionable recommendations based on your results:

### Low Context Relevance (<70%)
- Optimize query rewriting and expansion
- Tune similarity thresholds  
- Consider better embedding models
- Enable hybrid search if using only semantic/keyword

### Low Context Sufficiency (<60%)
- Increase `top_k` for retrieval
- Add more comprehensive source documents
- Enable surrounding chunks for more context
- Improve chunking strategy

### High Hallucination Rate (>30%)
- Strengthen answer faithfulness constraints
- Improve context grounding in generation
- Use more conservative generation parameters
- Add explicit "I don't know" handling

### Poor Performance on Specific Reasoning Types
- **Numerical**: Improve structured data extraction
- **Temporal**: Add timeline-aware processing
- **Tabular**: Enhance table parsing and QA
- **Multiple Constraints**: Improve multi-step reasoning

## Files Structure

```
tests/evaluation/
├── __init__.py                          # Package initialization
├── rag_evaluator.py                    # Core evaluation framework
├── frames_benchmark.py                 # FRAMES benchmark runner  
├── evaluation_metrics.py               # Advanced metrics calculations
├── frames_knowledge_builder.py         # Official Wikipedia corpus builder
├── run_frames_benchmark.py             # Command line interface (custom KBs)
├── run_official_frames_benchmark.py    # Official FRAMES evaluation
├── demo_evaluation.py                  # Interactive demos
├── test_rag_evaluation.py              # Comprehensive test suite
└── README.md                           # This documentation

Generated Data:
├── frames_benchmark.tsv                # Downloaded FRAMES dataset
├── frames_wikipedia_corpus/            # Official Wikipedia articles
│   ├── text_corpus/                   # Processed text files
│   ├── wikipedia_articles_list.json   # Complete article index
│   └── download_summary.json          # Download statistics
├── evaluation_results/                 # Evaluation outputs
└── official_frames_results/            # Official benchmark results
```

## Testing

Run the evaluation framework tests:

```bash
cd agentflow
python -m pytest tests/evaluation/ -v
```

Run integration tests:

```bash
python -m pytest tests/evaluation/test_rag_evaluation.py::TestIntegrationRAGEvaluation -v
```

## Advanced Usage

### Custom Evaluation Pipeline

```python
from tests.evaluation.rag_evaluator import RAGEvaluator
from tests.evaluation.evaluation_metrics import AdvancedEvaluationMetrics

# Create custom evaluator with advanced metrics
metrics_calc = AdvancedEvaluationMetrics()
evaluator = RAGEvaluator()

# Evaluate with detailed metrics
detailed_metrics = metrics_calc.calculate_comprehensive_metrics(
    predicted_answer="Machine learning is AI",
    gold_answer="Machine learning is artificial intelligence",
    retrieved_contexts=contexts,
    relevant_contexts=relevant_docs
)

print(f"F1 Score: {detailed_metrics.f1_score:.3f}")
print(f"BLEU-4: {detailed_metrics.bleu_4:.3f}")
print(f"ROUGE-L: {detailed_metrics.rouge_l:.3f}")
```

### Statistical Analysis

```python
from tests.evaluation.evaluation_metrics import calculate_statistical_significance

# Compare two system configurations
config_a_results = [0.65, 0.70, 0.68, 0.72, 0.69]  # Accuracy scores
config_b_results = [0.60, 0.63, 0.61, 0.65, 0.62]

significance = calculate_statistical_significance(config_a_results, config_b_results)

if significance['is_significant']:
    print(f"Configuration A significantly outperforms B (p={significance['p_value']:.3f})")
    print(f"Effect size: {significance['effect_size']} (Cohen's d={significance['cohens_d']:.2f})")
```

### Continuous Monitoring

```python
# Set up periodic evaluation
import schedule

def run_weekly_evaluation():
    runner = FramesBenchmarkRunner(max_questions=100)
    results = await runner.run_evaluation()
    
    # Alert if performance drops
    if results.overall_accuracy < 0.55:  # Threshold
        send_alert(f"RAG performance dropped to {results.overall_accuracy:.1%}")

schedule.every().monday.at("09:00").do(run_weekly_evaluation)
```

## Community & Contribution

- **Baselines**: Compare against published academic benchmarks
- **Metrics**: Follow ARES, RAGChecker, and other standard frameworks
- **Extensibility**: Easy to add new metrics and benchmarks
- **Reproducibility**: Deterministic evaluation with configurable seeds

## References

1. **ARES**: Automated RAG Evaluation (https://arxiv.org/abs/2311.09476)
2. **RAGChecker**: Fine-grained RAG Diagnostics (https://arxiv.org/abs/2408.08067)
3. **FRAMES**: Google's Factuality & Reasoning Benchmark (https://huggingface.co/datasets/google/frames-benchmark)
4. **Best Practices**: Google Cloud RAG Optimization Guide

---

## 🏆 **Official FRAMES Benchmark Results**

Your results using the official methodology will be **scientifically comparable** to published research:

```
📊 OFFICIAL FRAMES BENCHMARK RESULTS
================================================================================

📊 COMPARISON TO PUBLISHED BASELINES
--------------------------------------------------
Our System: 58.3%

Published FRAMES Baselines (Gemini-Pro-1.5-0514):
• Naive prompting: 40.8%
• BM25 retrieval (4 docs): 47.4%  
• Oracle retrieval: 72.9%
• Multi-step retrieval & reasoning: 66.0%

🎯 PERFORMANCE LEVEL: ⭐ VERY GOOD - Approaching multi-step performance

📈 RESEARCH IMPACT:
• Your 58.3% accuracy can be directly compared to published research
• Using official Wikipedia corpus ensures fair comparison  
• Results are reproducible and scientifically valid

🔬 TECHNICAL DETAILS:
• Knowledge Base: 2,507 Wikipedia articles
• Questions Evaluated: 824
• Evaluation Model: GPT-4o-mini (cost-effective)
```

---

🚀 **Ready to evaluate your RAG system?** 

**For scientific comparison:** `python run_official_frames_benchmark.py --max-questions 20`

**For custom testing:** `python run_frames_benchmark.py --max-questions 20`
