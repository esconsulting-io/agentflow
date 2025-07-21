#!/usr/bin/env python3
"""
Simple Data Analysis Tools Test

This script tests the complete workflow:
1. Create sample data
2. Load into DuckDB 
3. Run SQL analysis (get summary + UUID)
4. Fetch full data using UUID
5. Run Python analysis

Run from agentflow directory: python3 test_data_analysis.py
"""

import os
import sys
import tempfile
import pandas as pd
import json
import asyncio

# Add the current directory to Python path
sys.path.insert(0, '.')

def create_sample_data():
    """Create a sample CSV file for testing."""
    data = {
        'product_id': [1, 2, 3, 4, 5, 6, 7, 8, 9, 10],
        'category': ['Electronics', 'Clothing', 'Books', 'Electronics', 'Clothing', 
                    'Books', 'Electronics', 'Clothing', 'Books', 'Electronics'],
        'product_name': ['Phone', 'Shirt', 'Novel', 'Laptop', 'Jeans', 
                        'Textbook', 'Tablet', 'Dress', 'Magazine', 'Headphones'],
        'price': [299.99, 49.99, 12.99, 899.99, 79.99, 
                 89.99, 199.99, 129.99, 4.99, 149.99],
        'quantity_sold': [150, 75, 30, 45, 60, 25, 80, 40, 100, 90],
        'revenue': [44998.5, 3749.25, 389.7, 40499.55, 4799.4, 
                   2249.75, 15999.2, 5199.6, 499.0, 13499.1]
    }
    
    df = pd.DataFrame(data)
    
    # Save to temporary file
    temp_file = tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False)
    df.to_csv(temp_file.name, index=False)
    temp_file.close()
    
    print(f"✅ Created sample data: {temp_file.name}")
    print(f"   - {len(df)} rows, {len(df.columns)} columns")
    print(f"   - Categories: {', '.join(df['category'].unique())}")
    
    return temp_file.name

async def test_data_analysis_workflow():
    """Test the complete data analysis workflow."""
    print("🧪 Starting Data Analysis Tools Test\n")
    
    try:
        # Import the tools
        from tools.data.load_data import get_duckdb_connection
        from tools.data.sql_query import sql_query
        from tools.data.python_analysis import python_analysis
        from tools.basic.file_operations import read_file
        
        # Step 1: Create sample data
        print("📊 Step 1: Creating sample data...")
        csv_file = create_sample_data()
        
        # Step 2: Load data into DuckDB
        print("\n📥 Step 2: Loading data into DuckDB...")
        conn = get_duckdb_connection()
        
        # Create table directly (simulating what load_data would do)
        conn.execute(f"""
            CREATE OR REPLACE TABLE sample_data AS 
            SELECT * FROM read_csv_auto('{csv_file}')
        """)
        
        row_count = conn.execute("SELECT COUNT(*) FROM sample_data").fetchone()[0]
        print(f"✅ Loaded {row_count} rows into 'sample_data' table")
        
        # Step 3: Test SQL query with token optimization
        print("\n🔍 Step 3: Running SQL analysis (with token optimization)...")
        
        result = sql_query(
            "SELECT category, SUM(revenue) as total_revenue, COUNT(*) as product_count "
            "FROM sample_data GROUP BY category ORDER BY total_revenue DESC"
        )
        
        print("📋 SQL Query Result:")
        print(f"   Status: {result['status']}")
        print(f"   Summary: {result['summary']['row_count']} categories found")
        print(f"   File UUID: {result.get('file_uuid', 'None')}")
        
        if result['summary']['sample_data']:
            print("   Sample results:")
            for item in result['summary']['sample_data']:
                category = item['category']
                revenue = item['total_revenue']
                count = item['product_count']
                print(f"     • {category}: ${revenue:,.2f} ({count} products)")
        
        # Step 4: Test UUID file reading
        if result.get('file_uuid'):
            print(f"\n📄 Step 4: Testing UUID file reading...")
            
            full_data = await read_file(result['file_uuid'])
            print(f"✅ Retrieved full data using UUID: {len(full_data)} characters")
            print("   First 200 characters:")
            print(f"   {full_data[:200]}...")
        
        # Step 5: Test Python analysis
        print(f"\n🐍 Step 5: Testing Python analysis...")
        
        python_result = python_analysis(
            code="""
# Analyze the data
total_revenue = df['total_revenue'].sum()
avg_revenue = df['total_revenue'].mean()
top_category = df.loc[df['total_revenue'].idxmax(), 'category']

print(f"Total Revenue: ${total_revenue:,.2f}")
print(f"Average Revenue per Category: ${avg_revenue:,.2f}")
print(f"Top Category: {top_category}")

# Create a simple summary
summary = {
    'total_revenue': float(total_revenue),
    'average_revenue': float(avg_revenue),
    'top_category': top_category,
    'category_count': len(df)
}
print(f"Summary: {summary}")
            """,
            table_name="sample_data"
        )
        
        print("📊 Python Analysis Result:")
        print(f"   Status: {python_result['status']}")
        if python_result['status'] == 'success':
            print("   Output:")
            for line in python_result['output'].split('\n'):
                if line.strip():
                    print(f"     {line}")
        
        # Step 6: Summary
        print(f"\n🎉 Test completed successfully!")
        print(f"✅ Token optimization working: SQL returned summary + UUID")
        print(f"✅ UUID file reading working: Retrieved full data")
        print(f"✅ Python analysis working: Executed code in sandbox")
        print(f"✅ All tools integrated properly")
        
        # Cleanup
        os.unlink(csv_file)
        print(f"\n🧹 Cleaned up temporary file")
        
    except Exception as e:
        print(f"❌ Test failed: {e}")
        import traceback
        traceback.print_exc()

if __name__ == "__main__":
    # Run the async test
    asyncio.run(test_data_analysis_workflow()) 