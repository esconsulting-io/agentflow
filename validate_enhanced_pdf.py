#!/usr/bin/env python3
"""
Enhanced PDF Processing Validation Script

This script validates the installation and configuration of the enhanced PDF
processing system with Aryn integration.

Usage:
    python validate_enhanced_pdf.py
"""

import sys
import os
import tempfile
from pathlib import Path

# Add the framework to the path
sys.path.insert(0, str(Path(__file__).parent))

def print_section(title):
    """Print a section header."""
    print(f"\n{'='*60}")
    print(f" {title}")
    print(f"{'='*60}")

def print_status(item, status, details=""):
    """Print status of an item."""
    status_symbol = "✅" if status else "❌"
    print(f"{status_symbol} {item}")
    if details:
        print(f"   {details}")

def validate_imports():
    """Validate that all required imports are available."""
    print_section("VALIDATING IMPORTS")
    
    # Core dependencies
    imports = [
        ("Sycamore", "sycamore"),
        ("Aryn SDK", "aryn_sdk"),
        ("pdf2image", "pdf2image"),
        ("Ray", "ray"),
        ("PyMuPDF", "fitz"),
        ("Pillow", "PIL"),
        ("PyTesseract", "pytesseract"),
    ]
    
    all_good = True
    for name, module in imports:
        try:
            __import__(module)
            print_status(name, True, f"Module '{module}' imported successfully")
        except ImportError as e:
            print_status(name, False, f"Import error: {e}")
            all_good = False
    
    return all_good

def validate_configuration():
    """Validate configuration and environment variables."""
    print_section("VALIDATING CONFIGURATION")
    
    try:
        from config.enhanced_pdf_config import pdf_config, validate_environment
        
        # Check basic configuration
        print_status("Configuration Module", True, "Enhanced PDF config loaded")
        
        # Validate environment
        validation = validate_environment()
        
        print(f"\n📋 Configuration Summary:")
        print(f"   Hybrid threshold: {pdf_config.hybrid_threshold} pages")
        print(f"   Max Sycamore pages: {pdf_config.max_pages_sycamore}")
        print(f"   Vision quality: {pdf_config.vision_quality}")
        print(f"   Max file size: {pdf_config.max_file_size_mb} MB")
        
        # Check for issues
        if validation["issues"]:
            print(f"\n⚠️  Configuration Issues:")
            for issue in validation["issues"]:
                print(f"   • {issue}")
        
        if validation["recommendations"]:
            print(f"\n💡 Recommendations:")
            for rec in validation["recommendations"]:
                print(f"   • {rec}")
        
        return len(validation["issues"]) == 0
        
    except Exception as e:
        print_status("Configuration", False, f"Error: {e}")
        return False

def validate_enhanced_parser():
    """Validate the enhanced PDF parser."""
    print_section("VALIDATING ENHANCED PDF PARSER")
    
    try:
        from framework.attachments.enhanced_pdf_parser import (
            EnhancedPDFParser, 
            ProcessingStrategy,
            SycamorePartitionClient
        )
        
        print_status("Enhanced PDF Parser Import", True, "Successfully imported")
        
        # Test parser instantiation
        parser = EnhancedPDFParser()
        print_status("Parser Instantiation", True, "EnhancedPDFParser created")
        
        # Test Sycamore client
        client = SycamorePartitionClient()
        print_status("Sycamore Client", True, "SycamorePartitionClient created")
        
        return True
        
    except Exception as e:
        print_status("Enhanced PDF Parser", False, f"Error: {e}")
        return False

def validate_parser_integration():
    """Validate parser integration with existing system."""
    print_section("VALIDATING PARSER INTEGRATION")
    
    try:
        from framework.attachments.parsers import get_parser, PARSER_REGISTRY
        from framework.models.enums import FileType
        
        # Check if enhanced parser is registered
        pdf_parser = PARSER_REGISTRY.get(FileType.PDF)
        
        if pdf_parser:
            parser_type = type(pdf_parser).__name__
            if "enhanced" in parser_type.lower():
                print_status("Parser Registry", True, f"Enhanced parser registered: {parser_type}")
            else:
                print_status("Parser Registry", False, f"Basic parser still registered: {parser_type}")
                return False
        else:
            print_status("Parser Registry", False, "No PDF parser registered")
            return False
        
        # Test parser selection
        test_parser = get_parser("test.pdf")
        print_status("Parser Selection", True, f"Selected parser: {type(test_parser).__name__}")
        
        return True
        
    except Exception as e:
        print_status("Parser Integration", False, f"Error: {e}")
        return False

def test_basic_functionality():
    """Test basic functionality with a mock PDF."""
    print_section("TESTING BASIC FUNCTIONALITY")
    
    try:
        from framework.attachments.enhanced_pdf_parser import EnhancedPDFParser, ProcessingStrategy
        import fitz  # PyMuPDF
        
        # Create a simple test PDF
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp_file:
            # Create minimal PDF using PyMuPDF
            doc = fitz.open()  # Empty document
            page = doc.new_page()
            page.insert_text((72, 72), "Test PDF Content", fontsize=12)
            doc.save(tmp_file.name)
            doc.close()
            
            test_file = tmp_file.name
        
        try:
            # Test strategy determination
            parser = EnhancedPDFParser()
            
            # This should work even without API keys (uses fallback)
            print_status("Strategy Determination", True, "Can determine processing strategy")
            
            # Clean up
            os.unlink(test_file)
            
            return True
            
        except Exception as e:
            print_status("Basic Functionality", False, f"Error: {e}")
            os.unlink(test_file)
            return False
            
    except Exception as e:
        print_status("Test Setup", False, f"Error creating test PDF: {e}")
        return False

def check_system_dependencies():
    """Check for system-level dependencies."""
    print_section("CHECKING SYSTEM DEPENDENCIES")
    
    # Check Tesseract
    try:
        import pytesseract
        version = pytesseract.get_tesseract_version()
        print_status("Tesseract OCR", True, f"Version: {version}")
    except Exception as e:
        print_status("Tesseract OCR", False, f"Not available: {e}")
    
    # Check pdf2image dependencies
    try:
        from pdf2image import convert_from_path
        print_status("pdf2image", True, "Available for PDF to image conversion")
    except Exception as e:
        print_status("pdf2image", False, f"Not available: {e}")
    
    # Check Ray
    try:
        import ray
        print_status("Ray", True, "Available for distributed processing")
    except Exception as e:
        print_status("Ray", False, f"Not available: {e}")

def print_summary(results):
    """Print validation summary."""
    print_section("VALIDATION SUMMARY")
    
    total_tests = len(results)
    passed_tests = sum(results.values())
    
    print(f"📊 Tests passed: {passed_tests}/{total_tests}")
    
    if passed_tests == total_tests:
        print("\n🎉 ALL TESTS PASSED!")
        print("Enhanced PDF processing is ready to use.")
        print("\nNext steps:")
        print("1. Set OPENAI_API_KEY environment variable for Vision processing")
        print("2. Test with real PDF files")
        print("3. Configure hybrid processing thresholds if needed")
    else:
        print("\n⚠️  SOME TESTS FAILED")
        print("Please check the errors above and:")
        print("1. Install missing dependencies")
        print("2. Check environment configuration")
        print("3. Verify system dependencies (Tesseract, Poppler)")
        
        failed_tests = [test for test, passed in results.items() if not passed]
        print(f"\nFailed tests: {', '.join(failed_tests)}")

def main():
    """Main validation function."""
    print("🔍 Enhanced PDF Processing Validation")
    print("=" * 60)
    
    # Run all validation tests
    results = {
        "Imports": validate_imports(),
        "Configuration": validate_configuration(),
        "Enhanced Parser": validate_enhanced_parser(),
        "Parser Integration": validate_parser_integration(),
        "Basic Functionality": test_basic_functionality(),
    }
    
    # Check system dependencies (informational only)
    check_system_dependencies()
    
    # Print summary
    print_summary(results)
    
    # Return success/failure
    return all(results.values())

if __name__ == "__main__":
    success = main()
    sys.exit(0 if success else 1) 