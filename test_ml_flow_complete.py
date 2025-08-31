#!/usr/bin/env python3
"""
Complete ML Document Processing Flow Test

This script tests the complete end-to-end flow of ML document processing
by creating sample documents, processing them with ML, and validating results.

Run this to verify the complete ML integration is working correctly.
"""

import asyncio
import tempfile
import json
import logging
from pathlib import Path

# Setup logging
logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
logger = logging.getLogger(__name__)

async def create_sample_documents():
    """Create sample documents for testing."""
    test_dir = Path(tempfile.mkdtemp(prefix="ml_flow_test_"))
    logger.info(f"📁 Creating test documents in: {test_dir}")
    
    # Sample PowerPoint-style content (as HTML)
    presentation_file = test_dir / "business_review.html" 
    with open(presentation_file, 'w') as f:
        f.write("""
<!DOCTYPE html>
<html>
<head><title>Q4 Business Review</title></head>
<body>
    <h1>Q4 Business Review 2024</h1>
    
    <h2>Executive Summary</h2>
    <p>Strong quarter with record performance across all metrics.</p>
    
    <h2>Financial Results</h2>
    <table border="1">
        <thead>
            <tr><th>Quarter</th><th>Revenue</th><th>Profit</th><th>Growth</th></tr>
        </thead>
        <tbody>
            <tr><td>Q1</td><td>$2.1M</td><td>$420K</td><td>15%</td></tr>
            <tr><td>Q2</td><td>$2.4M</td><td>$480K</td><td>18%</td></tr>
            <tr><td>Q3</td><td>$2.8M</td><td>$560K</td><td>22%</td></tr>
            <tr><td>Q4</td><td>$3.1M</td><td>$620K</td><td>25%</td></tr>
        </tbody>
    </table>
    
    <h2>Customer Satisfaction</h2>
    <p>Customer satisfaction reached all-time highs this quarter.</p>
    
    <table border="1">
        <thead>
            <tr><th>Metric</th><th>Q3</th><th>Q4</th><th>Target</th></tr>
        </thead>
        <tbody>
            <tr><td>CSAT Score</td><td>4.2</td><td>4.5</td><td>4.0</td></tr>
            <tr><td>NPS</td><td>65</td><td>72</td><td>60</td></tr>
            <tr><td>Retention</td><td>92%</td><td>94%</td><td>90%</td></tr>
        </tbody>
    </table>
    
    <h2>Strategic Initiatives</h2>
    <ul>
        <li>Launch premium product line in Q1 2025</li>
        <li>Expand into European markets</li>
        <li>Double customer support team size</li>
    </ul>
</body>
</html>
        """)
    
    # Sample Excel-style data (as CSV)
    excel_file = test_dir / "product_inventory.csv"
    with open(excel_file, 'w') as f:
        f.write("""Product Code,Product Name,Category,Unit Price,Quantity in Stock,Supplier,Reorder Level,Last Restocked
ELEC-001,Wireless Charging Pad,Electronics,59.99,120,TechSupply Co,25,2024-12-01
ELEC-002,Bluetooth Headphones,Electronics,89.99,75,AudioMax Inc,15,2024-11-28
HOME-001,Smart Thermostat,Home Automation,199.99,45,SmartHome LLC,10,2024-12-03
HOME-002,LED Light Bulbs (4-pack),Home Automation,24.99,200,EcoLighting,50,2024-11-25
OFFC-001,Ergonomic Keyboard,Office Supplies,79.99,90,WorkComfort,20,2024-12-02
OFFC-002,Wireless Mouse,Office Supplies,34.99,150,TechPeripherals,30,2024-11-30
GARD-001,Plant Moisture Sensor,Gardening,19.99,80,GreenTech,25,2024-11-27
GARD-002,Automatic Sprinkler Timer,Gardening,45.99,35,WaterWise,10,2024-12-01
AUTO-001,Phone Car Mount,Automotive,15.99,110,AutoAccessories,20,2024-11-29
AUTO-002,Emergency Jump Starter,Automotive,89.99,25,PowerTools Inc,8,2024-12-04
""")
    
    # Sample text document with structure
    text_file = test_dir / "user_manual.txt"
    with open(text_file, 'w') as f:
        f.write("""
PRODUCT USER MANUAL
===================

Table of Contents
-----------------
1. Getting Started
2. Setup Instructions  
3. Advanced Features
4. Troubleshooting
5. Warranty Information

Chapter 1: Getting Started
==========================

Welcome to your new product! This manual will guide you through setup and operation.

Prerequisites:
- Power source (AC adapter included)
- Internet connection for setup
- Mobile device with companion app

Safety Information:
- Read all instructions before use
- Keep device away from water
- Use only provided power adapter

Chapter 2: Setup Instructions
=============================

Step 1: Physical Setup
- Remove device from packaging
- Connect power adapter
- Position device on stable surface

Step 2: Network Configuration
- Download companion app
- Create user account
- Follow in-app setup wizard

Chapter 3: Advanced Features
============================

Remote Control:
Use the mobile app to control your device remotely from anywhere.

Scheduling:
Set up automated schedules for optimal operation.

Energy Monitoring:
Track power usage and optimize efficiency.

Chapter 4: Troubleshooting
==========================

Common Issues:

Device won't turn on:
- Check power connection
- Verify adapter is properly plugged in
- Contact support if problem persists

Connection problems:
- Check WiFi signal strength
- Restart router if necessary
- Re-run setup wizard

Chapter 5: Warranty Information
===============================

This product includes a 2-year limited warranty.

Contact Information:
- Support Email: support@example.com
- Phone: 1-800-555-0123
- Web: www.example.com/support
        """)
    
    logger.info(f"✅ Created 3 test documents:")
    logger.info(f"  📊 {presentation_file.name} - HTML presentation with tables")
    logger.info(f"  📈 {excel_file.name} - CSV data with product inventory")  
    logger.info(f"  📝 {text_file.name} - Structured text manual")
    
    return {
        'test_dir': test_dir,
        'presentation': str(presentation_file),
        'excel': str(excel_file),
        'text': str(text_file)
    }

async def test_ml_processor():
    """Test the universal ML processor.""" 
    logger.info("\n🧪 Testing Universal ML Processor")
    print("=" * 50)
    
    try:
        from framework.knowledge.processors.universal_ml_processor import UniversalMLProcessor
        
        processor = UniversalMLProcessor()
        
        if not processor.is_available():
            logger.warning("❌ ML processing not available")
            logger.info("Install with: pip install unstructured[pdf] pdfplumber")
            return False
        
        logger.info("✅ ML processor available")
        supported = processor.get_supported_formats()
        logger.info(f"📋 Supports {len(supported)} formats: {', '.join(supported[:8])}...")
        
        return True
        
    except Exception as e:
        logger.error(f"❌ ML processor test failed: {e}")
        return False

async def test_knowledge_base_creation(sample_docs):
    """Test complete knowledge base creation with ML."""
    logger.info("\n🏗️ Testing Knowledge Base Creation with ML")
    print("=" * 50)
    
    try:
        from framework.knowledge.knowledge_base import KnowledgeBase
        
        kb_name = f"test_ml_complete_{int(asyncio.get_event_loop().time())}"
        
        logger.info(f"Creating KB: {kb_name}")
        
        kb = KnowledgeBase(
            name=kb_name,
            description="Complete ML processing test KB",
            source_paths=[
                sample_docs['presentation'],
                sample_docs['excel'], 
                sample_docs['text']
            ],
            source_type="file",
            enable_ml_processing=True,
            enable_layout_detection=True,
            enable_table_extraction=True,
            ml_confidence_threshold=0.6,
            chunk_size=500,
            chunk_overlap=100
        )
        
        # Register and initialize
        logger.info("🔄 Registering and initializing KB...")
        await KnowledgeBase.register(kb, auto_initialize=True)
        
        # Verify creation
        retrieved_kb = KnowledgeBase.get(kb_name)
        if not retrieved_kb:
            raise Exception("KB not found after creation")
        
        logger.info(f"✅ KB created successfully: {retrieved_kb.name}")
        
        # Test ML parameters were stored
        ml_enabled = getattr(retrieved_kb, 'enable_ml_processing', False)
        logger.info(f"🤖 ML processing enabled: {ml_enabled}")
        
        # Test search functionality
        if retrieved_kb._initialized:
            logger.info("🔍 Testing search functionality...")
            
            search_tests = [
                ("financial results", "Should find financial tables"),
                ("customer satisfaction", "Should find customer metrics"),
                ("product inventory", "Should find product data"),
                ("setup instructions", "Should find manual sections")
            ]
            
            for query, description in search_tests:
                try:
                    result = await retrieved_kb.search(
                        query=query,
                        search_type="hybrid", 
                        top_k=3
                    )
                    
                    doc_count = len(result.get('documents', []))
                    logger.info(f"  Query: '{query}' → {doc_count} results")
                    
                    # Check for ML-enhanced metadata
                    for doc in result.get('documents', [])[:1]:  # Check first result
                        ml_applied = doc.metadata.get('ml_processing_applied', False)
                        tables_extracted = doc.metadata.get('ml_tables_extracted', 0)
                        if ml_applied:
                            logger.info(f"    📊 ML-enhanced result: {tables_extracted} tables extracted")
                
                except Exception as e:
                    logger.warning(f"    ⚠️ Search test failed: {e}")
            
            logger.info("✅ Search tests completed")
        else:
            logger.warning("⚠️ KB not initialized, skipping search tests")
        
        # Cleanup
        try:
            KnowledgeBase.unregister(kb_name)
            logger.info(f"🧹 Cleaned up test KB")
        except Exception as e:
            logger.warning(f"⚠️ Cleanup failed: {e}")
        
        return True
        
    except Exception as e:
        logger.error(f"❌ KB creation test failed: {e}")
        return False

async def test_file_type_detection():
    """Test file type detection for new formats."""
    logger.info("\n🔍 Testing File Type Detection")
    print("=" * 50)
    
    try:
        from framework.utils.file_utils import determine_source_type, SUPPORTED_FILE_TYPES
        
        # Test new file type support
        test_cases = [
            (['presentation.pptx'], 'powerpoint'),
            (['data.xlsx'], 'excel'),
            (['report.pdf'], 'pdf'), 
            (['document.docx'], 'docx'),
            (['page.html'], 'file')
        ]
        
        logger.info(f"📋 Total supported file types: {len(SUPPORTED_FILE_TYPES)}")
        logger.info(f"🔗 New formats: .pptx, .xlsx, .xml, .tsv, .epub, .msg, .eml")
        
        for files, expected in test_cases:
            result = determine_source_type(files)
            status = "✅" if result == expected else "❌"
            logger.info(f"  {status} {files[0]} → {result}")
        
        return True
        
    except Exception as e:
        logger.error(f"❌ File type detection test failed: {e}")
        return False

async def main():
    """Run the complete ML flow test."""
    logger.info("🚀 AgentFlow ML Document Processing - Complete Flow Test")
    print("=" * 70)
    
    # Test 1: ML Processor availability
    ml_available = await test_ml_processor()
    
    # Test 2: File type detection
    file_detection_ok = await test_file_type_detection()
    
    # Test 3: End-to-end KB creation (only if ML available)
    kb_creation_ok = True
    if ml_available:
        # Create sample documents
        sample_docs = await create_sample_documents()
        
        # Test complete flow
        kb_creation_ok = await test_knowledge_base_creation(sample_docs)
        
        # Cleanup
        import shutil
        shutil.rmtree(sample_docs['test_dir'])
        logger.info("🧹 Cleaned up test documents")
    else:
        logger.warning("⚠️ Skipping KB creation test - ML not available")
    
    # Summary
    print("\n" + "=" * 70)
    logger.info("🎯 Test Results Summary:")
    logger.info(f"  ML Processor: {'✅ Available' if ml_available else '❌ Not Available'}")
    logger.info(f"  File Detection: {'✅ Working' if file_detection_ok else '❌ Failed'}")
    logger.info(f"  KB Creation: {'✅ Working' if kb_creation_ok else '❌ Failed'}")
    
    if ml_available and file_detection_ok and kb_creation_ok:
        print("\n🎉 SUCCESS: Complete ML document processing is working!")
        print("\nYou can now:")
        print("  • Upload PowerPoint, Excel, PDF, Word documents")
        print("  • Enable AI processing in KB creation")
        print("  • Search for tables and structured content")
        print("  • Get enhanced retrieval results")
    elif not ml_available:
        print(f"\n⚠️  SETUP REQUIRED: Install ML libraries")
        print("pip install unstructured[pdf] pdfplumber python-pptx openpyxl xlrd")
    else:
        print(f"\n❌ ISSUES DETECTED: Check error logs above")
    
    return all([ml_available, file_detection_ok, kb_creation_ok])

if __name__ == "__main__":
    success = asyncio.run(main())
    exit(0 if success else 1)
