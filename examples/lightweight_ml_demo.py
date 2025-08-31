#!/usr/bin/env python3
"""
Lightweight ML Document Processing Demo

This script demonstrates how to use the new lightweight ML inference system 
for extracting document elements like tables, headers, sections, etc.

No heavy ML models required - just install unstructured and pdfplumber!
"""

import asyncio
import logging
from pathlib import Path
import sys
import os

# Add agentflow to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from framework.knowledge.ml.model_manager import ModelManager
from framework.knowledge.ml.layout_recognizer import MLLayoutDetector
from framework.knowledge.ml.table_recognizer import MLTableExtractor

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
logger = logging.getLogger(__name__)

async def demo_model_manager():
    """Demonstrate model manager capabilities."""
    print("🔧 Model Manager Demo")
    print("=" * 50)
    
    manager = ModelManager()
    info = manager.get_model_info()
    
    print(f"ML Available: {manager.is_available()}")
    print(f"ONNX Runtime: {info['ml_available']}")
    print(f"CUDA Available: {info['cuda_available']}")
    print("\nLightweight Libraries:")
    for lib, available in info['lightweight_libraries'].items():
        status = "✅" if available else "❌"
        print(f"  {lib}: {status}")
    
    if info['available_models']:
        print(f"\nONNX Models: {info['available_models']}")
    else:
        print("\nONNX Models: None (using lightweight approach)")
    
    print()

async def demo_layout_detection():
    """Demonstrate layout detection."""
    print("📄 Layout Detection Demo")
    print("=" * 50)
    
    detector = MLLayoutDetector()
    
    if not detector.is_available():
        print("❌ Layout detection not available")
        print("Install with: pip install unstructured[pdf]")
        return
    
    print("✅ Layout detection ready!")
    print("Available element types:", detector.labels)
    
    # For demo purposes, we'll just show the initialization
    # In practice, you'd pass real file paths:
    # results = await detector.detect_layout_ml(["sample.pdf"])
    
    print("\nUsage example:")
    print("  results = await detector.detect_layout_ml(['document.pdf'])")
    print("  for elements in results:")
    print("    for element in elements:")
    print("      print(f'{element[\"type\"]}: {element[\"text\"][:50]}...')")
    
    print()

async def demo_table_extraction():
    """Demonstrate table extraction."""
    print("📊 Table Extraction Demo") 
    print("=" * 50)
    
    extractor = MLTableExtractor()
    
    if not extractor.is_available():
        print("❌ Table extraction not available")
        print("Install with: pip install unstructured[pdf] pdfplumber")
        return
    
    print("✅ Table extraction ready!")
    print("Available extraction methods:")
    if hasattr(extractor, 'unstructured_available') and extractor.unstructured_available:
        print("  - unstructured (general documents)")
    if hasattr(extractor, 'pdfplumber_available') and extractor.pdfplumber_available:
        print("  - pdfplumber (enhanced PDF tables)")
    
    print("\nUsage example:")
    print("  results = await extractor.extract_tables_ml(['data.pdf'])")
    print("  for tables in results:")
    print("    for table in tables:")
    print("      print(f'Table: {table[\"shape\"]} - {len(table[\"headers\"])} columns')")
    print("      print(f'Headers: {table[\"headers\"]}')")
    
    print()

async def demo_installation_check():
    """Check what needs to be installed."""
    print("🔍 Installation Check")
    print("=" * 50)
    
    dependencies = [
        ("unstructured", "Document element extraction"),
        ("pdfplumber", "Enhanced PDF table extraction"), 
        ("pandas", "Table data manipulation (usually already installed)")
    ]
    
    for lib, description in dependencies:
        try:
            __import__(lib)
            print(f"✅ {lib}: Available - {description}")
        except ImportError:
            print(f"❌ {lib}: Missing - {description}")
            print(f"   Install with: pip install {lib}")
    
    print("\nRecommended installation:")
    print("pip install unstructured[pdf] pdfplumber")
    print()

async def main():
    """Run the complete demo."""
    print("🚀 Lightweight ML Document Processing Demo")
    print("=" * 60)
    print()
    
    await demo_installation_check()
    await demo_model_manager()
    await demo_layout_detection()  
    await demo_table_extraction()
    
    print("✨ Demo Complete!")
    print("\nNext steps:")
    print("1. Install missing dependencies if any")
    print("2. Try processing your own documents")
    print("3. Check the README.md for detailed usage examples")
    print()
    print("For production use, the system automatically uses these")
    print("lightweight libraries through the HybridVisionProcessor!")

if __name__ == "__main__":
    asyncio.run(main())
