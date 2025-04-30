import os
import re
import logging
import aiohttp
from typing import Optional, Tuple
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

def extract_documentation_link(docstring: str) -> Optional[str]:
    """
    Extract a single documentation link from a docstring.
    The docstring should contain exactly one link, either to a local file or URL.
    
    Args:
        docstring: The docstring to parse
        
    Returns:
        Optional[str]: The documentation link if found, None otherwise
        
    Raises:
        ValueError: If multiple links are found in the docstring
    """
    if not docstring:
        return None
        
    # Look for "Documentation:" followed by a link
    doc_pattern = r'Documentation:\s*([^\s]+)'
    doc_matches = re.findall(doc_pattern, docstring)
    
    # Find all URLs in the docstring
    url_pattern = r'http[s]?://(?:[a-zA-Z]|[0-9]|[$-_@.&+]|[!*\\(\\),]|(?:%[0-9a-fA-F][0-9a-fA-F]))+'
    urls = re.findall(url_pattern, docstring)
    
    # Find all local file paths (assuming they're relative to current directory)
    file_pattern = r'[\w\-./\\]+\.(?:md|txt|rst|html|htm)$'
    files = re.findall(file_pattern, docstring)
    
    # Combine all potential documentation links
    all_links = doc_matches + [url for url in urls if url not in doc_matches] + [file for file in files if file not in doc_matches]
    
    if not all_links:
        return None
        
    if len(all_links) > 1:
        raise ValueError("Multiple documentation links found in docstring. Please provide only one link.")
        
    return all_links[0]

def is_local_file(link: str) -> bool:
    """
    Determine if a documentation link points to a local file.
    
    Args:
        link: The documentation link to check
        
    Returns:
        bool: True if the link points to a local file, False if it's a URL
    """
    parsed = urlparse(link)
    return not parsed.scheme and not parsed.netloc

async def get_documentation_content(link: str) -> Optional[str]:
    """
    Retrieve the content of documentation from either a local file or URL.
    
    Args:
        link: The documentation link (file path or URL)
        
    Returns:
        Optional[str]: The documentation content if successfully retrieved, None otherwise
    """
    try:
        if is_local_file(link):
            return await get_local_file_content(link)
        else:
            return await get_url_content(link)
    except Exception as e:
        logger.error(f"Failed to retrieve documentation content from {link}: {e}")
        return None

async def get_local_file_content(file_path: str) -> Optional[str]:
    """
    Read the content of a local documentation file.
    
    Args:
        file_path: Path to the documentation file
        
    Returns:
        Optional[str]: The file content if successfully read, None otherwise
    """
    try:
        # Ensure the file path is relative to the current directory
        if not os.path.exists(file_path):
            logger.error(f"Documentation file not found: {file_path}")
            return None
            
        async with aiohttp.ClientSession() as session:
            async with session.get(f"file://{os.path.abspath(file_path)}") as response:
                if response.status == 200:
                    return await response.text()
                else:
                    logger.error(f"Failed to read documentation file: {file_path}")
                    return None
    except Exception as e:
        logger.error(f"Error reading documentation file {file_path}: {e}")
        return None

async def get_url_content(url: str) -> Optional[str]:
    """
    Scrape the content from a documentation URL.
    
    Args:
        url: The documentation URL
        
    Returns:
        Optional[str]: The scraped content if successful, None otherwise
    """
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url) as response:
                if response.status == 200:
                    return await response.text()
                else:
                    logger.error(f"Failed to retrieve documentation from URL: {url}")
                    return None
    except Exception as e:
        logger.error(f"Error retrieving documentation from URL {url}: {e}")
        return None 