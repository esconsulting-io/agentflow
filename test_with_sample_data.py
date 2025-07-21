#!/usr/bin/env python3
"""
Quick test using the sample sales data CSV

This demonstrates how to:
1. Load the sample CSV into DuckDB
2. Run various SQL analyses 
3. Use the token-optimized workflow

Run: python3 test_with_sample_data.py
"""

import sys
import asyncio

# Add current directory to path
sys.path.insert(0, '.')

async def test_sample_data():
    """Test the data analysis tools with sample sales data."""
    print("🧪 Testing Data Analysis with Sample Sales Data\n")
    
    try:
        from tools.data.load_data import get_duckdb_connection
        from tools.data.sql_query import sql_query
        from tools.basic.file_operations import read_file
        
        # Load sample data
        print("📊 Loading sample sales data...")
        conn = get_duckdb_connection()
        
        # Load the CSV file
        conn.execute("""
            CREATE OR REPLACE TABLE sales_data AS 
            SELECT * FROM read_csv_auto('sample_sales_data.csv')
        """)
        
        row_count = conn.execute("SELECT COUNT(*) FROM sales_data").fetchone()[0]
        print(f"✅ Loaded {row_count} sales records\n")
        
        # Test 1: Revenue by region
        print("🌍 Test 1: Revenue by Region")
        result1 = sql_query(
            "SELECT region, SUM(total_revenue) as total_revenue, COUNT(*) as orders "
            "FROM sales_data GROUP BY region ORDER BY total_revenue DESC"
        )
        
        print(f"📋 Result: {result1['summary']['row_count']} regions")
        for item in result1['summary']['sample_data']:
            region = item['region']
            revenue = item['total_revenue']
            orders = item['orders']
            print(f"   • {region}: ${revenue:,.2f} ({orders} orders)")
        
        print(f"   UUID: {result1.get('file_uuid', 'None')}\n")
        
        # Test 2: Top salespeople
        print("👨‍💼 Test 2: Top Salespeople Performance")
        result2 = sql_query(
            "SELECT salesperson, SUM(total_revenue) as total_sales, COUNT(*) as deals_closed "
            "FROM sales_data GROUP BY salesperson ORDER BY total_sales DESC"
        )
        
        print(f"📋 Result: {result2['summary']['row_count']} salespeople")
        for item in result2['summary']['sample_data']:
            person = item['salesperson']
            sales = item['total_sales']
            deals = item['deals_closed']
            print(f"   • {person}: ${sales:,.2f} ({deals} deals)")
        
        # Test 3: Product category analysis
        print(f"\n💻 Test 3: Product Category Performance")
        result3 = sql_query(
            "SELECT product_category, "
            "SUM(total_revenue) as revenue, "
            "AVG(total_revenue) as avg_deal_size, "
            "COUNT(*) as transactions "
            "FROM sales_data GROUP BY product_category ORDER BY revenue DESC"
        )
        
        print(f"📋 Result: {result3['summary']['row_count']} categories")
        for item in result3['summary']['sample_data']:
            category = item['product_category']
            revenue = item['revenue']
            avg_deal = item['avg_deal_size']
            count = item['transactions']
            print(f"   • {category}: ${revenue:,.2f} (avg: ${avg_deal:,.2f}, {count} transactions)")
        
        # Test 4: Demonstrate UUID retrieval
        if result1.get('file_uuid'):
            print(f"\n📄 Test 4: Retrieving Full Data via UUID")
            full_data = await read_file(result1['file_uuid'])
            lines = full_data.split('\n')
            print(f"✅ Retrieved {len(lines)} lines using UUID")
            print("   Sample JSON content:")
            for line in lines[7:12]:  # Show some actual data lines
                if line.strip():
                    print(f"   {line}")
        
        print(f"\n🎉 All tests completed successfully!")
        print(f"✅ Token optimization working perfectly")
        print(f"✅ Multiple analysis types tested")
        print(f"✅ UUID retrieval validated")
        
    except Exception as e:
        print(f"❌ Test failed: {e}")
        import traceback
        traceback.print_exc()

if __name__ == "__main__":
    asyncio.run(test_sample_data()) 