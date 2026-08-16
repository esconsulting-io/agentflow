"""Excel text extraction for knowledge ingestion (.xlsx, .xls)."""

from framework.logging.enhanced_logger import get_logger
from framework.utils.timeout_utils import run_with_timeout

logger = get_logger()


async def read_excel(file_path: str, max_rows: int | None = 1000) -> tuple[str, dict]:
    """
    Reads an Excel file and returns its content with metadata.

    Requires pandas - will fail if not installed.

    Args:
        file_path: Path to the Excel file
        max_rows: Maximum rows to read per sheet (default 1000; None reads all rows)
    """

    def read_sync() -> tuple[str, dict]:
        import pandas as pd

        # Read all sheets
        all_sheets = pd.read_excel(file_path, sheet_name=None, nrows=max_rows)

        content_parts = []
        metadata = {"sheet_count": len(all_sheets), "sheets": []}

        for sheet_name, df in all_sheets.items():
            # Skip empty sheets
            if df.empty:
                continue

            sheet_metadata = {
                "sheet_name": sheet_name,
                "rows": len(df),
                "columns": len(df.columns),
                "column_names": list(df.columns),
            }

            # One compact CSV line per row (header included): unlike ``to_string``,
            # rows are not padded to the widest cell, so chunk windows hold whole rows.
            sheet_content = [f"\n=== SHEET: {sheet_name} ==="]
            sheet_content.append(f"Dimensions: {len(df)} rows × {len(df.columns)} columns")
            sheet_content.append("\nData:")
            sheet_content.append(df.to_csv(index=False).rstrip("\n"))

            # Add summary statistics for numeric columns
            numeric_cols = df.select_dtypes(include=["number"]).columns
            if len(numeric_cols) > 0:
                sheet_content.append("\nNumeric column summaries:")
                for col in numeric_cols[:5]:  # Limit to first 5 numeric columns
                    series = df[col].dropna()
                    if len(series) > 0:
                        sheet_content.append(
                            f"  {col}: min={series.min():.2f}, max={series.max():.2f}, mean={series.mean():.2f}"
                        )

            content_parts.append("\n".join(sheet_content))
            metadata["sheets"].append(sheet_metadata)

        content = "\n\n".join(content_parts)
        logger.debug(f"Extracted content from Excel: {len(content)} chars, {len(all_sheets)} sheets")

        return content, metadata

    return await run_with_timeout(
        read_sync,
        timeout_type="general",
        wrap_errors=False,
    )
