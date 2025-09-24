#!/usr/bin/env python3
"""
AI-Powered Knowledge Base Creation Demo

This script demonstrates the enhanced AI features for knowledge base creation,
including automatic configuration of advanced settings and chunking optimization.
"""

import asyncio
import logging
import tempfile
from pathlib import Path

# Setup logging
logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)


async def create_sample_documents_for_ai_demo():
    """Create diverse sample documents to demonstrate AI configuration."""
    test_dir = Path(tempfile.mkdtemp(prefix="ai_kb_demo_"))
    logger.info(f"📁 Creating sample documents in: {test_dir}")

    # 1. Financial Report (PDF-style content)
    financial_report = test_dir / "Q4_Financial_Report.html"
    with open(financial_report, "w") as f:
        f.write(
            """
<!DOCTYPE html>
<html><head><title>Q4 2024 Financial Report</title></head><body>

<h1>Q4 2024 Financial Performance Report</h1>

<h2>Executive Summary</h2>
<p>Q4 2024 delivered exceptional results with record revenue and strong profit margins across all business units.</p>

<h2>Revenue Performance</h2>
<table border="1">
    <thead><tr><th>Quarter</th><th>Revenue</th><th>Growth %</th><th>Profit Margin</th></tr></thead>
    <tbody>
        <tr><td>Q1 2024</td><td>$2.1M</td><td>15%</td><td>22%</td></tr>
        <tr><td>Q2 2024</td><td>$2.4M</td><td>18%</td><td>24%</td></tr>
        <tr><td>Q3 2024</td><td>$2.8M</td><td>22%</td><td>26%</td></tr>
        <tr><td>Q4 2024</td><td>$3.1M</td><td>25%</td><td>28%</td></tr>
    </tbody>
</table>

<h2>Market Analysis</h2>
<p>Market conditions remained favorable with strong customer demand and expansion opportunities.</p>

</body></html>
        """
        )

    # 2. PowerPoint Presentation (structured slides)
    presentation = test_dir / "Product_Roadmap_2025.txt"
    with open(presentation, "w") as f:
        f.write(
            """
PRODUCT ROADMAP 2025
===================

Slide 1: Vision Statement
-------------------------
Building the future of productivity through intelligent automation and seamless user experiences.

Slide 2: Key Initiatives
------------------------
• AI-powered document processing
• Enhanced collaboration features  
• Mobile-first design improvements
• Enterprise security enhancements

Slide 3: Timeline
----------------
Q1 2025: AI document processing beta
Q2 2025: Collaboration suite launch
Q3 2025: Mobile app release
Q4 2025: Enterprise features rollout

Slide 4: Success Metrics
-----------------------
Target: 50% increase in user engagement
Goal: 99.9% uptime reliability  
Objective: 90% customer satisfaction
        """
        )

    # 3. Technical Documentation (Markdown-style)
    tech_docs = test_dir / "API_Documentation.md"
    with open(tech_docs, "w") as f:
        f.write(
            """
# API Documentation

## Overview

This API provides comprehensive access to our platform's core functionality including user management, data processing, and analytics.

## Authentication

All API requests must include a valid API key in the header:
```
Authorization: Bearer your-api-key-here
```

## Endpoints

### User Management
- `GET /api/users` - List users
- `POST /api/users` - Create user
- `PUT /api/users/{id}` - Update user
- `DELETE /api/users/{id}` - Delete user

### Data Processing  
- `POST /api/process/document` - Process document
- `GET /api/process/status/{id}` - Check processing status
- `POST /api/process/batch` - Batch processing

### Analytics
- `GET /api/analytics/usage` - Usage statistics
- `GET /api/analytics/performance` - Performance metrics

## Error Handling

The API uses standard HTTP status codes:
- `200` - Success
- `400` - Bad Request
- `401` - Unauthorized
- `404` - Not Found
- `500` - Internal Server Error

## Rate Limiting

Requests are limited to 1000 per hour per API key.
        """
        )

    # 4. Data File (CSV)
    product_data = test_dir / "product_inventory.csv"
    with open(product_data, "w") as f:
        f.write(
            """Product ID,Product Name,Category,Unit Price,Stock,Supplier,Last Updated
TECH-001,Wireless Headphones,Electronics,$89.99,150,AudioTech Inc,2024-01-15
TECH-002,Smartphone Case,Electronics,$24.99,300,ProtectPlus,2024-01-12
HOME-001,Smart Thermostat,Home Automation,$199.99,75,TempControl LLC,2024-01-18
HOME-002,LED Light Strip,Home Automation,$34.99,200,BrightLights Co,2024-01-10
OFFC-001,Ergonomic Mouse,Office Supplies,$49.99,120,WorkComfort,2024-01-14
OFFC-002,Standing Desk Converter,Office Supplies,$149.99,45,DeskSolutions,2024-01-16
"""
        )

    logger.info("✅ Created diverse sample documents:")
    logger.info(f"  📊 {financial_report.name} - Financial report with tables")
    logger.info(f"  🎯 {presentation.name} - Presentation with structured content")
    logger.info(f"  📚 {tech_docs.name} - Technical documentation with code examples")
    logger.info(f"  📈 {product_data.name} - Product inventory data")

    return {
        "test_dir": test_dir,
        "files": [financial_report, presentation, tech_docs, product_data],
    }


async def demo_ai_recommendations():
    """Demonstrate what AI recommendations would look like for different file types."""

    print("\n🤖 AI Knowledge Base Configuration Examples")
    print("=" * 60)

    scenarios = [
        {
            "name": "Financial Reports",
            "files": [
                "Q4_report.pdf",
                "budget_analysis.xlsx",
                "revenue_presentation.pptx",
            ],
            "expected_config": {
                "chunk_size": 800,
                "chunking_strategy": "recursive",
                "enable_ml_processing": True,
                "enable_table_extraction": True,
                "enable_reranking": True,
                "vector_db_type": "chroma",  # For financial filtering
            },
        },
        {
            "name": "Technical Documentation",
            "files": ["API_docs.md", "user_guide.md", "README.md"],
            "expected_config": {
                "chunk_size": 1000,
                "chunking_strategy": "markdown",
                "enable_ml_processing": True,
                "enable_layout_detection": True,
                "enable_llm_enrichment": True,
                "vector_db_type": "faiss",
            },
        },
        {
            "name": "Code Repository",
            "files": ["main.py", "utils.js", "config.json"],
            "expected_config": {
                "chunk_size": 1200,
                "chunking_strategy": "code",
                "enable_ml_processing": False,  # Not useful for code
                "enable_reranking": False,  # Small collection
                "vector_db_type": "faiss",
            },
        },
    ]

    for scenario in scenarios:
        print(f"\n📁 Scenario: {scenario['name']}")
        print(f"   Files: {', '.join(scenario['files'])}")
        print("   AI would configure:")

        for key, value in scenario["expected_config"].items():
            print(f"     {key}: {value}")


async def test_ai_configuration_logic():
    """Test the AI configuration logic with sample files."""

    print("\n🧪 Testing AI Configuration Logic")
    print("=" * 60)

    # Create sample documents
    sample_docs = await create_sample_documents_for_ai_demo()

    try:
        from framework.knowledge.knowledge_base import KnowledgeBase

        print("\n📊 File Analysis:")
        for file_path in sample_docs["files"]:
            file_size = file_path.stat().st_size
            extension = file_path.suffix.lower()
            print(f"  {file_path.name}: {file_size} bytes, type: {extension}")

        print("\n🎯 AI would recommend for this collection:")
        print("   File types: Mixed (HTML, TXT, MD, CSV)")
        print("   Recommended strategy: 'recursive' (good for mixed content)")
        print("   Chunk size: 700-900 (moderate, good for structured docs)")
        print("   ML processing: TRUE (has HTML with tables)")
        print("   Table extraction: TRUE (has CSV and HTML tables)")
        print("   Layout detection: TRUE (has structured documents)")
        print("   Reranking: FALSE (small collection, 4 files)")
        print("   Vector DB: 'faiss' (simple, no complex filtering needed)")

        # Test with ML processing
        kb = KnowledgeBase(
            name="ai_demo_kb",
            description="AI-configured demo knowledge base",
            source_paths=[str(f) for f in sample_docs["files"]],
            source_type="file",
            # AI-recommended configuration
            chunk_size=800,
            chunk_overlap=120,  # 15% of chunk_size
            chunking_strategy="recursive",
            enable_ml_processing=True,
            enable_layout_detection=True,
            enable_table_extraction=True,
            ml_confidence_threshold=0.6,
            enable_reranking=False,  # Small collection
            vector_db_type="faiss",
        )

        print("\n✅ Created demo KB with AI-recommended settings:")
        print(f"   Name: {kb.name}")
        print(f"   ML Processing: {kb.enable_ml_processing}")
        print(f"   Chunk Size: {kb.chunk_size}")
        print(f"   Strategy: {kb.chunking_strategy}")

    except Exception as e:
        print(f"⚠️ Demo creation failed (expected in test environment): {e}")

    finally:
        # Cleanup
        import shutil

        shutil.rmtree(sample_docs["test_dir"])
        print("\n🧹 Cleaned up demo files")


async def main():
    """Run the AI KB creation demo."""

    print("🚀 AI-Powered Knowledge Base Creation Demo")
    print("=" * 70)

    print("\n🎯 New AI Features:")
    print("  ✨ Complete configuration recommendations")
    print("  🔧 Technical settings optimization")
    print("  📊 File type analysis and smart defaults")
    print("  🤖 Chunking strategy recommendations")
    print("  🛠️ ML processing auto-configuration")

    await demo_ai_recommendations()
    await test_ai_configuration_logic()

    print("\n" + "=" * 70)
    print("🎉 AI Demo Complete!")
    print("\nNow when users:")
    print("  1. Toggle 'Use AI' mode in KB creation")
    print("  2. Upload their documents")
    print("  3. Click 'Configure with AI'")
    print("\nAI will automatically:")
    print("  • Suggest name, description, icon, tags")
    print("  • Configure optimal chunk size and overlap")
    print("  • Choose best chunking strategy")
    print("  • Enable ML processing for Office/PDF files")
    print("  • Configure table/layout extraction")
    print("  • Set up reranking for large collections")
    print("  • Choose appropriate vector database")
    print("\n🚀 Making KB creation effortless!")


if __name__ == "__main__":
    asyncio.run(main())
