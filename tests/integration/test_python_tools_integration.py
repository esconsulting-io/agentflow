"""
Integration Tests for Python Tools - Real Execution Testing

These tests validate that Python tools work correctly with actual code execution,
real workspace operations, and genuine DuckDB integration. No mocks are used
for the core functionality being tested.

CRITICAL: These tests MUST be allowed to fail when actual functionality is broken.
The purpose is to catch real integration issues, not to make tests pass.

Test Coverage:
- Real Python subprocess execution via python_runner
- Real sandboxed Python execution via python_analysis  
- Real DuckDB table integration
- Real workspace and file operations
- Error scenarios with actual failures
- Performance under realistic workloads
"""

import asyncio
import os
import tempfile
import time
import pandas as pd
import numpy as np
import json
import shutil
from pathlib import Path
from typing import Dict, Any, List
import pytest

# Import the tools we're testing
from agentflow.tools.data.python_runner import python_runner
from agentflow.tools.data.python_analysis import python_analysis, python_stats
from agentflow.tools.data.load_data import load_data, get_duckdb_connection


class TestPythonRunnerIntegration:
    """Integration tests for python_runner tool with real execution."""

    def test_basic_python_execution(self, tmp_path):
        """Test basic Python code execution in subprocess."""
        code = '''
import sys
import os
print("Python version:", sys.version)
print("Working directory:", os.getcwd())
result = 2 + 2
print("Calculation result:", result)
with open("test_output.txt", "w") as f:
    f.write(f"Result: {result}")
'''
        
        result = python_runner(
            code=code,
            workspace_dir=str(tmp_path),
            filename="test_script.py",
            timeout=30
        )
        
        # Validate execution success
        assert result["status"] == "success", f"Execution failed: {result.get('stderr', 'Unknown error')}"
        assert result["return_code"] == 0
        
        # Validate output content
        stdout = result["stdout"]
        assert "Python version:" in stdout
        assert "Calculation result: 4" in stdout
        
        # Validate file creation
        assert "test_output.txt" in [f["path"] for f in result["artifacts"]["files"]]
        
        # Validate workspace directory
        assert os.path.exists(result["workspace_dir"])
        output_file = Path(result["workspace_dir"]) / "test_output.txt"
        assert output_file.exists()
        assert "Result: 4" in output_file.read_text()

    def test_python_with_dependencies(self, tmp_path):
        """Test Python execution with common data science libraries."""
        code = '''
import pandas as pd
import numpy as np
import json

# Create sample data
data = {
    "name": ["Alice", "Bob", "Charlie"],
    "age": [25, 30, 35],
    "score": [85.5, 90.2, 78.8]
}

df = pd.DataFrame(data)
print("DataFrame created:")
print(df.head())

# Basic operations
mean_age = df["age"].mean()
max_score = df["score"].max()

# Save results
results = {
    "mean_age": float(mean_age),
    "max_score": float(max_score),
    "row_count": len(df),
    "columns": list(df.columns)
}

with open("outputs/analysis_results.json", "w") as f:
    json.dump(results, f, indent=2)

print("Analysis completed!")
print(f"Mean age: {mean_age}")
print(f"Max score: {max_score}")
'''
        
        result = python_runner(
            code=code,
            workspace_dir=str(tmp_path),
            timeout=60
        )
        
        assert result["status"] == "success", f"Execution failed: {result.get('stderr')}"
        assert "DataFrame created:" in result["stdout"]
        assert "Analysis completed!" in result["stdout"]
        assert "Mean age: 30.0" in result["stdout"]
        
        # Validate JSON output file
        results_file = Path(result["workspace_dir"]) / "outputs" / "analysis_results.json"
        assert results_file.exists()
        
        import json
        results_data = json.loads(results_file.read_text())
        assert results_data["mean_age"] == 30.0
        assert results_data["max_score"] == 90.2
        assert results_data["row_count"] == 3

    def test_python_with_auxiliary_files(self, tmp_path):
        """Test Python execution with pre-created auxiliary files."""
        # Create auxiliary files
        auxiliary_files = {
            "data/input.csv": "name,value\nItem1,100\nItem2,200\nItem3,150",
            "config/settings.json": '{"multiplier": 1.5, "threshold": 120}',
            "templates/output_template.txt": "Processing {count} items with total value: {total}"
        }
        
        code = '''
import pandas as pd
import json

# Read configuration
with open("config/settings.json", "r") as f:
    config = json.load(f)

# Read and process data
df = pd.read_csv("data/input.csv")
df["adjusted_value"] = df["value"] * config["multiplier"]
high_value_items = df[df["adjusted_value"] > config["threshold"]]

# Read template and generate output
with open("templates/output_template.txt", "r") as f:
    template = f.read()

output = template.format(
    count=len(high_value_items),
    total=high_value_items["adjusted_value"].sum()
)

print("Processing complete!")
print(f"High value items: {len(high_value_items)}")
print(f"Total adjusted value: {high_value_items['adjusted_value'].sum()}")

# Save processed data
high_value_items.to_csv("outputs/high_value_items.csv", index=False)

with open("outputs/summary.txt", "w") as f:
    f.write(output)
'''
        
        result = python_runner(
            code=code,
            workspace_dir=str(tmp_path),
            files=auxiliary_files,
            timeout=60
        )
        
        assert result["status"] == "success", f"Execution failed: {result.get('stderr')}"
        assert "Processing complete!" in result["stdout"]
        # With threshold 120 and multiplier 1.5, all three rows exceed threshold (150, 300, 225)
        assert "High value items: 3" in result["stdout"]
        assert "Total adjusted value: 675.0" in result["stdout"]
        
        # Validate output files
        output_csv = Path(result["workspace_dir"]) / "outputs" / "high_value_items.csv"
        summary_txt = Path(result["workspace_dir"]) / "outputs" / "summary.txt"
        
        assert output_csv.exists()
        assert summary_txt.exists()
        
        # Validate processed data - all items exceed threshold now
        processed_df = pd.read_csv(output_csv)
        assert len(processed_df) == 3  # All 3 items should be included
        assert "adjusted_value" in processed_df.columns

    def test_python_error_handling(self, tmp_path):
        """Test error handling with actual Python errors."""
        error_code = '''
import pandas as pd

# This will cause a real error
df = pd.read_csv("nonexistent_file.csv")
'''
        
        result = python_runner(
            code=error_code,
            workspace_dir=str(tmp_path),
            timeout=30
        )
        
        assert result["status"] == "error"
        assert result["return_code"] != 0
        assert "FileNotFoundError" in result["stderr"] or "No such file" in result["stderr"]

    def test_python_timeout_handling(self, tmp_path):
        """Test timeout handling with actual long-running code."""
        timeout_code = '''
import time

print("Starting long operation...")
# This should timeout
for i in range(100):
    time.sleep(1)  # Sleep for 100 seconds total
    print(f"Step {i}")
'''
        
        result = python_runner(
            code=timeout_code,
            workspace_dir=str(tmp_path),
            timeout=5  # 5 second timeout
        )
        
        assert result["status"] == "error"
        assert "timed out" in result["message"].lower()


class TestPythonAnalysisIntegration:
    """Integration tests for python_analysis tool with real sandboxed execution."""

    @pytest.fixture
    def sample_table_data(self, tmp_path):
        """Create a sample DuckDB table for testing."""
        # Create sample CSV data
        df = pd.DataFrame({
            "product_id": range(1, 101),
            "product_name": [f"Product_{i}" for i in range(1, 101)],
            "category": ["Electronics", "Books", "Clothing"] * 33 + ["Electronics"],
            "price": [10.0 + i * 2.5 for i in range(100)],
            "quantity": [50 - (i % 50) for i in range(100)],
            "sales_date": pd.date_range("2024-01-01", periods=100, freq="D")
        })
        
        csv_path = tmp_path / "sample_products.csv"
        df.to_csv(csv_path, index=False)
        
        # Mock attachment system for load_data
        def mock_get_attachment_content(file_id):
            return {
                "metadata": {
                    "original_name": "sample_products.csv",
                    "file_type": ".csv",
                    "file_path": str(csv_path),
                }
            }
        
        # Import and patch
        import agentflow.tools.data.load_data as ld
        original_func = ld.get_attachment_content
        ld.get_attachment_content = mock_get_attachment_content
        
        # Load data into DuckDB
        load_result = load_data(file_ids=["test-file"], table_prefix="integration_test")
        assert load_result["status"] in ("success", "warning")
        table_name = load_result["loaded_tables"][0]
        
        yield table_name, df
        
        # Cleanup
        ld.get_attachment_content = original_func

    def test_basic_data_analysis(self, sample_table_data):
        """Test basic data analysis with real DuckDB integration."""
        table_name, original_df = sample_table_data
        
        analysis_code = '''
import pandas as pd
import numpy as np

# Basic DataFrame operations
print(f"DataFrame shape: {df.shape}")
print(f"Columns: {list(df.columns)}")

# Statistical analysis
price_stats = {
    "mean": float(df["price"].mean()),
    "median": float(df["price"].median()),
    "std": float(df["price"].std()),
    "min": float(df["price"].min()),
    "max": float(df["price"].max())
}

# Category analysis
category_counts = df["category"].value_counts().to_dict()

# Combined results
result = {
    "row_count": len(df),
    "column_count": len(df.columns),
    "price_statistics": price_stats,
    "category_distribution": category_counts,
    "total_quantity": int(df["quantity"].sum()),
    "analysis_type": "integration_test"
}

print("Analysis completed successfully!")
print(f"Analyzed {len(df)} records")
'''
        
        analysis_result = python_analysis(
            code=analysis_code,
            table_name=table_name
        )
        
        # Validate successful execution
        assert analysis_result["status"] == "success", f"Analysis failed: {analysis_result.get('message')}"
        assert analysis_result["table_used"] == table_name
        assert "Analysis completed successfully!" in analysis_result["output"]
        
        # Validate results structure
        result_data = analysis_result["result"]["result"]
        assert result_data["row_count"] == 100
        assert result_data["column_count"] == 6
        assert "price_statistics" in result_data
        assert "category_distribution" in result_data
        assert result_data["analysis_type"] == "integration_test"
        
        # Validate statistical calculations
        price_stats = result_data["price_statistics"]
        assert price_stats["mean"] > 0
        assert price_stats["min"] < price_stats["max"]
        assert len(result_data["category_distribution"]) == 3  # Electronics, Books, Clothing

    def test_complex_pandas_operations(self, sample_table_data):
        """Test complex pandas operations with real data processing."""
        table_name, _ = sample_table_data
        
        complex_code = '''
import pandas as pd
import numpy as np

# Data transformations
df["price_category"] = pd.cut(df["price"], bins=3, labels=["Low", "Medium", "High"])
df["revenue"] = df["price"] * df["quantity"]
df["month"] = pd.to_datetime(df["sales_date"]).dt.month

# Groupby operations
monthly_revenue = df.groupby("month")["revenue"].sum().to_dict()
category_stats = df.groupby("category").agg({
    "price": ["mean", "std", "count"],
    "quantity": "sum",
    "revenue": "sum"
}).round(2)

# Advanced operations
price_percentiles = df["price"].quantile([0.25, 0.5, 0.75]).to_dict()
correlation_matrix = df[["price", "quantity", "revenue"]].corr().to_dict()

# Complex result structure - flatten category_stats to avoid tuple keys
category_analysis_flat = {}
for col in category_stats.columns:
    col_key = f"{col[0]}_{col[1]}" if isinstance(col, tuple) else str(col)
    category_analysis_flat[col_key] = category_stats[col].to_dict()

result = {
    "monthly_revenue": {str(k): float(v) for k, v in monthly_revenue.items()},
    "price_percentiles": {str(k): float(v) for k, v in price_percentiles.items()},
    "category_analysis": category_analysis_flat,
    "correlations": {k: {k2: float(v2) for k2, v2 in v.items()} for k, v in correlation_matrix.items()},
    "total_records_processed": len(df),
    "unique_categories": df["category"].nunique(),
    "date_range": {
        "start": str(df["sales_date"].min()),
        "end": str(df["sales_date"].max())
    }
}

print("Complex analysis completed!")
print(f"Processed {len(df)} records across {df['category'].nunique()} categories")
'''
        
        analysis_result = python_analysis(
            code=complex_code,
            table_name=table_name
        )
        
        assert analysis_result["status"] == "success", f"Complex analysis failed: {analysis_result.get('message')}"
        
        result_data = analysis_result["result"]["result"]
        assert result_data["total_records_processed"] == 100
        assert result_data["unique_categories"] == 3
        assert "monthly_revenue" in result_data
        assert "correlations" in result_data
        assert "category_analysis" in result_data

    def test_error_scenarios_with_real_failures(self, sample_table_data):
        """Test error handling with actual pandas/Python errors."""
        table_name, _ = sample_table_data
        
        # Test with code that will cause actual pandas error
        error_code = '''
import pandas as pd

# This will cause a real KeyError
invalid_column = df["nonexistent_column"]
result = {"should_not_reach": "this_point"}
'''
        
        result = python_analysis(
            code=error_code,
            table_name=table_name
        )
        
        assert result["status"] == "error"
        # Handle case where result might be None
        error_info = result.get("result") or {}
        if isinstance(error_info, dict):
            error_text = str(error_info.get("error", ""))
        else:
            error_text = ""
        message_text = result.get("message", "")
        assert "KeyError" in error_text or "KeyError" in message_text

    def test_security_restrictions(self):
        """Test that security restrictions are actually enforced."""
        # Test that dangerous operations are blocked
        dangerous_code = '''
import os
import subprocess

# These should be blocked by security
os.system("echo 'should not execute'")
subprocess.run(["ls", "-la"])
result = {"blocked": "properly"}
'''
        
        result = python_analysis(code=dangerous_code)
        
        # Should fail due to security restrictions
        assert result["status"] == "error"
        assert "unsafe" in result["message"].lower() or "restricted" in result["message"].lower() or "not allowed" in result["message"].lower()


class TestPythonStatsIntegration:
    """Integration tests for python_stats tool."""

    @pytest.fixture  
    def numeric_table_data(self, tmp_path):
        """Create a table with numeric data for statistics testing."""
        # Create sample data with various numeric patterns
        np.random.seed(42)  # For reproducible tests
        df = pd.DataFrame({
            "metric_a": np.random.normal(100, 15, 1000),
            "metric_b": np.random.exponential(2, 1000), 
            "metric_c": np.random.uniform(0, 50, 1000),
            "category": np.random.choice(["X", "Y", "Z"], 1000),
            "timestamp": pd.date_range("2024-01-01", periods=1000, freq="H")
        })
        
        csv_path = tmp_path / "numeric_data.csv"
        df.to_csv(csv_path, index=False)
        
        # Mock and load data
        def mock_get_attachment_content(file_id):
            return {
                "metadata": {
                    "original_name": "numeric_data.csv", 
                    "file_type": ".csv",
                    "file_path": str(csv_path),
                }
            }
        
        import agentflow.tools.data.load_data as ld
        original_func = ld.get_attachment_content
        ld.get_attachment_content = mock_get_attachment_content
        
        load_result = load_data(file_ids=["numeric-test"], table_prefix="stats_test")
        table_name = load_result["loaded_tables"][0]
        
        yield table_name, df
        
        ld.get_attachment_content = original_func

    def test_comprehensive_statistics_analysis(self, numeric_table_data):
        """Test comprehensive statistical analysis with real calculations."""
        table_name, original_df = numeric_table_data
        
        result = python_stats(
            table_name=table_name,
            include_correlations=True
        )
        
        assert result["status"] == "success", f"Stats analysis failed: {result.get('message')}"
        
        # Validate result structure
        result_data = result["result"]
        assert "descriptive_stats" in result_data
        assert "data_info" in result_data
        assert "shape" in result_data
        assert "correlations" in result_data
        
        # Validate descriptive statistics
        desc_stats = result_data["descriptive_stats"]
        assert "metric_a" in desc_stats
        assert "metric_b" in desc_stats
        assert "metric_c" in desc_stats
        
        # Validate shape information
        shape_info = result_data["shape"]
        assert shape_info["rows"] == 1000
        assert shape_info["columns"] == 3  # Only numeric columns
        
        # Validate correlations
        correlations = result_data["correlations"]
        assert "metric_a" in correlations
        assert "metric_b" in correlations
        assert "metric_c" in correlations

    def test_specific_columns_analysis(self, numeric_table_data):
        """Test statistics analysis with specific column selection."""
        table_name, _ = numeric_table_data
        
        result = python_stats(
            table_name=table_name,
            columns=["metric_a", "metric_c"],
            include_correlations=True
        )
        
        assert result["status"] == "success"
        
        result_data = result["result"]
        desc_stats = result_data["descriptive_stats"]
        
        # Should only include specified columns
        assert "metric_a" in desc_stats
        assert "metric_c" in desc_stats
        assert "metric_b" not in desc_stats  # Should be excluded


class TestPythonToolsEndToEndIntegration:
    """End-to-end integration tests combining multiple Python tools."""

    def test_complete_data_analysis_workflow(self, tmp_path):
        """Test complete workflow: data loading → analysis → statistics."""
        # Step 1: Create and load data
        sample_data = pd.DataFrame({
            "customer_id": range(1, 201),
            "age": np.random.randint(18, 80, 200),
            "income": np.random.normal(50000, 15000, 200),
            "spending": np.random.normal(2000, 800, 200),
            "region": np.random.choice(["North", "South", "East", "West"], 200)
        })
        
        csv_path = tmp_path / "customer_data.csv"
        sample_data.to_csv(csv_path, index=False)
        
        def mock_get_attachment_content(file_id):
            return {
                "metadata": {
                    "original_name": "customer_data.csv",
                    "file_type": ".csv",
                    "file_path": str(csv_path),
                }
            }
        
        import agentflow.tools.data.load_data as ld
        original_func = ld.get_attachment_content
        ld.get_attachment_content = mock_get_attachment_content
        
        # Load data
        load_result = load_data(file_ids=["customer-data"], table_prefix="workflow_test")
        assert load_result["status"] in ("success", "warning")
        table_name = load_result["loaded_tables"][0]
        
        # Step 2: Perform analysis
        analysis_result = python_analysis(
            code='''
import pandas as pd
import numpy as np

# Customer segmentation analysis
df["spending_per_income"] = df["spending"] / df["income"]
df["age_group"] = pd.cut(df["age"], bins=[0, 30, 50, 70, 100], labels=["Young", "Middle", "Senior", "Elder"])

# Regional analysis
regional_stats = df.groupby("region").agg({
    "income": "mean",
    "spending": "mean", 
    "spending_per_income": "mean"
}).round(2)

# Age group analysis  
age_analysis = df.groupby("age_group").size().to_dict()

result = {
    "total_customers": len(df),
    "regional_analysis": regional_stats.to_dict(),
    "age_distribution": {str(k): int(v) for k, v in age_analysis.items()},
    "avg_spending_ratio": float(df["spending_per_income"].mean()),
    "workflow_step": "analysis_complete"
}
''',
            table_name=table_name
        )
        
        assert analysis_result["status"] == "success"
        analysis_data = analysis_result["result"]["result"]
        assert analysis_data["total_customers"] == 200
        assert analysis_data["workflow_step"] == "analysis_complete"
        assert "regional_analysis" in analysis_data
        
        # Step 3: Generate comprehensive statistics
        stats_result = python_stats(
            table_name=table_name,
            columns=["age", "income", "spending"],
            include_correlations=True
        )
        
        assert stats_result["status"] == "success"
        stats_data = stats_result["result"]
        assert "correlations" in stats_data
        assert "descriptive_stats" in stats_data
        
        # Cleanup
        ld.get_attachment_content = original_func

    def test_python_runner_with_analysis_results(self, tmp_path):
        """Test using python_runner to process python_analysis results."""
        # First, create a simple analysis result
        simple_analysis = python_analysis(
            code='''
import pandas as pd
result = {
    "summary": "Test analysis complete",
    "data_points": [1, 2, 3, 4, 5],
    "mean_value": 3.0
}
'''
        )
        
        assert simple_analysis["status"] == "success"
        
        # Now use python_runner to further process these results
        processing_code = f'''
import json
import pandas as pd

# Simulate receiving analysis results
analysis_results = {simple_analysis["result"]["result"]}

# Further processing
processed_data = {{
    "original_mean": analysis_results["mean_value"],
    "data_range": max(analysis_results["data_points"]) - min(analysis_results["data_points"]),
    "scaled_values": [x * 2 for x in analysis_results["data_points"]],
    "processing_timestamp": "2024-integration-test"
}}

# Save detailed report
with open("outputs/processing_report.json", "w") as f:
    json.dump({{
        "original_analysis": analysis_results,
        "processed_data": processed_data,
        "workflow": "integration_test_complete"
    }}, f, indent=2)

print("Processing workflow completed successfully!")
print(f"Original mean: {{processed_data['original_mean']}}")
print(f"Data range: {{processed_data['data_range']}}")
'''
        
        runner_result = python_runner(
            code=processing_code,
            workspace_dir=str(tmp_path),
            timeout=60
        )
        
        assert runner_result["status"] == "success"
        assert "Processing workflow completed successfully!" in runner_result["stdout"]
        
        # Validate generated report file
        report_file = Path(runner_result["workspace_dir"]) / "outputs" / "processing_report.json"
        assert report_file.exists()
        
        report_data = json.loads(report_file.read_text())
        assert report_data["workflow"] == "integration_test_complete"
        assert report_data["original_analysis"]["mean_value"] == 3.0
        assert report_data["processed_data"]["data_range"] == 4


if __name__ == "__main__":
    # Allow running tests directly for development
    pytest.main([__file__, "-v", "-s"])
