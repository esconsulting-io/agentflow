#!/usr/bin/env python3
"""
FRAMES Knowledge Base Builder

Downloads the official Wikipedia articles referenced in the FRAMES benchmark
to create the standard knowledge base used for fair RAG evaluation.

This ensures our evaluation results are directly comparable to published baselines.
"""

import asyncio
import pandas as pd
import requests
import time
import json
import re
from pathlib import Path
from typing import List, Dict, Set, Optional
from urllib.parse import unquote, urlparse
import logging

# Add agentflow to Python path
import sys
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

class FramesKnowledgeBuilder:
    """
    Builder for the official FRAMES benchmark knowledge base
    """
    
    def __init__(
        self,
        benchmark_file: str = "frames_benchmark.tsv",
        output_dir: str = "frames_wikipedia_corpus",
        delay_between_requests: float = 1.0,  # Be respectful to Wikipedia
        max_retries: int = 3
    ):
        """
        Initialize the FRAMES knowledge builder
        
        Args:
            benchmark_file: Path to FRAMES benchmark TSV file
            output_dir: Directory to save Wikipedia articles
            delay_between_requests: Delay between Wikipedia API requests
            max_retries: Maximum retries for failed requests
        """
        self.benchmark_file = Path(benchmark_file)
        self.output_dir = Path(output_dir)
        self.delay_between_requests = delay_between_requests
        self.max_retries = max_retries
        
        # Wikipedia API configuration
        self.wikipedia_api_url = "https://en.wikipedia.org/api/rest_v1/page/summary"
        self.wikipedia_content_api = "https://en.wikipedia.org/w/api.php"
        
        # Create output directory
        self.output_dir.mkdir(exist_ok=True)
        
        # Load and process benchmark data
        self.questions_df = None
        self.unique_articles = None
        self.load_benchmark_data()
    
    def load_benchmark_data(self):
        """Load FRAMES benchmark and extract unique Wikipedia articles"""
        logger.info(f"Loading FRAMES benchmark from {self.benchmark_file}")
        
        try:
            self.questions_df = pd.read_csv(self.benchmark_file, sep='\t')
            logger.info(f"Loaded {len(self.questions_df)} questions")
            
            # Extract all unique Wikipedia URLs
            wiki_cols = [col for col in self.questions_df.columns if col.startswith('wikipedia_link_')]
            all_links = []
            
            for col in wiki_cols:
                links = self.questions_df[col].dropna().unique()
                all_links.extend(links)
            
            # Clean and deduplicate
            unique_links = set()
            for link in all_links:
                if pd.notna(link) and isinstance(link, str) and link.strip():
                    # Handle URL encoding and normalize
                    cleaned_link = unquote(link.strip())
                    unique_links.add(cleaned_link)
            
            self.unique_articles = sorted(list(unique_links))
            logger.info(f"Found {len(self.unique_articles)} unique Wikipedia articles")
            
            # Save article list for reference
            articles_list_file = self.output_dir / "wikipedia_articles_list.json"
            with open(articles_list_file, 'w') as f:
                json.dump(self.unique_articles, f, indent=2)
            
            logger.info(f"Saved article list to {articles_list_file}")
            
        except Exception as e:
            logger.error(f"Failed to load benchmark data: {e}")
            raise
    
    def extract_article_title(self, wikipedia_url: str) -> str:
        """Extract Wikipedia article title from URL"""
        # Handle URLs like: https://en.wikipedia.org/wiki/Article_Title
        if '/wiki/' in wikipedia_url:
            title = wikipedia_url.split('/wiki/')[-1]
            # Handle URL fragments and anchors
            if '#' in title:
                title = title.split('#')[0]
            return unquote(title)
        else:
            logger.warning(f"Unexpected URL format: {wikipedia_url}")
            return wikipedia_url
    
    def get_wikipedia_content(self, article_title: str) -> Optional[Dict[str, str]]:
        """
        Fetch Wikipedia article content using Wikipedia API
        
        Returns:
            Dictionary with title, summary, and full_content
        """
        try:
            # Get page content using Wikipedia API
            params = {
                'action': 'query',
                'format': 'json',
                'titles': article_title,
                'prop': 'extracts|info',
                'exintro': False,  # Get full content, not just intro
                'explaintext': True,  # Get plain text
                'inprop': 'url'
            }
            
            response = requests.get(
                self.wikipedia_content_api, 
                params=params,
                timeout=30,
                headers={'User-Agent': 'FRAMES-RAG-Evaluator/1.0 (Educational Research)'}
            )
            response.raise_for_status()
            
            data = response.json()
            pages = data.get('query', {}).get('pages', {})
            
            if not pages:
                logger.warning(f"No content found for article: {article_title}")
                return None
            
            # Get the first (and should be only) page
            page_data = next(iter(pages.values()))
            
            if 'missing' in page_data:
                logger.warning(f"Wikipedia article not found: {article_title}")
                return None
            
            # Extract content
            title = page_data.get('title', article_title)
            extract = page_data.get('extract', '')
            url = page_data.get('fullurl', f"https://en.wikipedia.org/wiki/{article_title}")
            
            if not extract:
                logger.warning(f"Empty content for article: {article_title}")
                return None
            
            # Create structured content
            content = {
                'title': title,
                'url': url,
                'summary': extract[:500] + '...' if len(extract) > 500 else extract,
                'full_content': extract,
                'word_count': len(extract.split()),
                'char_count': len(extract)
            }
            
            return content
            
        except Exception as e:
            logger.error(f"Failed to fetch Wikipedia content for '{article_title}': {e}")
            return None
    
    async def download_all_articles(self, max_articles: Optional[int] = None) -> Dict[str, Dict]:
        """
        Download all Wikipedia articles referenced in FRAMES benchmark
        
        Args:
            max_articles: Limit number of articles (for testing)
            
        Returns:
            Dictionary mapping article titles to content
        """
        articles_to_download = self.unique_articles[:max_articles] if max_articles else self.unique_articles
        downloaded_articles = {}
        failed_articles = []
        
        logger.info(f"Downloading {len(articles_to_download)} Wikipedia articles...")
        
        # Progress tracking
        total_articles = len(articles_to_download)
        downloaded_count = 0
        
        for i, wikipedia_url in enumerate(articles_to_download, 1):
            article_title = self.extract_article_title(wikipedia_url)
            
            # Skip if already downloaded
            article_file = self.output_dir / f"{self.safe_filename(article_title)}.json"
            if article_file.exists():
                logger.debug(f"Article already exists: {article_title}")
                downloaded_count += 1
                continue
            
            logger.info(f"[{i}/{total_articles}] Downloading: {article_title}")
            
            # Download with retries
            content = None
            for attempt in range(self.max_retries):
                try:
                    content = self.get_wikipedia_content(article_title)
                    if content:
                        break
                    else:
                        logger.warning(f"Attempt {attempt + 1} failed for: {article_title}")
                        
                except Exception as e:
                    logger.warning(f"Attempt {attempt + 1} failed for '{article_title}': {e}")
                
                if attempt < self.max_retries - 1:
                    await asyncio.sleep(2 ** attempt)  # Exponential backoff
            
            if content:
                # Save article content
                with open(article_file, 'w', encoding='utf-8') as f:
                    json.dump(content, f, indent=2, ensure_ascii=False)
                
                downloaded_articles[article_title] = content
                downloaded_count += 1
                
                logger.debug(f"Saved article: {article_title} ({content['word_count']} words)")
            else:
                failed_articles.append(article_title)
                logger.error(f"Failed to download after {self.max_retries} attempts: {article_title}")
            
            # Be respectful to Wikipedia API
            if i < total_articles:
                await asyncio.sleep(self.delay_between_requests)
            
            # Progress update
            if i % 50 == 0:
                success_rate = (downloaded_count / i) * 100
                logger.info(f"Progress: {i}/{total_articles} processed, {downloaded_count} successful ({success_rate:.1f}%)")
        
        # Final summary
        success_rate = (downloaded_count / total_articles) * 100
        logger.info(f"Download complete: {downloaded_count}/{total_articles} articles successful ({success_rate:.1f}%)")
        
        if failed_articles:
            logger.warning(f"Failed to download {len(failed_articles)} articles:")
            for failed in failed_articles[:10]:  # Show first 10
                logger.warning(f"  - {failed}")
            if len(failed_articles) > 10:
                logger.warning(f"  ... and {len(failed_articles) - 10} more")
        
        # Save download summary
        summary = {
            'total_articles': total_articles,
            'downloaded_articles': downloaded_count,
            'failed_articles': len(failed_articles),
            'success_rate': success_rate,
            'failed_article_list': failed_articles,
            'download_timestamp': time.strftime("%Y-%m-%d %H:%M:%S")
        }
        
        summary_file = self.output_dir / "download_summary.json"
        with open(summary_file, 'w') as f:
            json.dump(summary, f, indent=2)
        
        logger.info(f"Download summary saved to: {summary_file}")
        
        return downloaded_articles
    
    def safe_filename(self, title: str) -> str:
        """Convert Wikipedia title to safe filename"""
        # Replace problematic characters
        safe_title = re.sub(r'[<>:"/\\|?*]', '_', title)
        safe_title = re.sub(r'[%]', '_percent_', safe_title)
        # Limit length
        if len(safe_title) > 200:
            safe_title = safe_title[:200]
        return safe_title
    
    def create_text_corpus(self) -> Path:
        """
        Convert downloaded JSON articles to text files for knowledge base creation
        
        Returns:
            Path to the text corpus directory
        """
        text_corpus_dir = self.output_dir / "text_corpus"
        text_corpus_dir.mkdir(exist_ok=True)
        
        json_files = list(self.output_dir.glob("*.json"))
        # Exclude metadata files
        json_files = [f for f in json_files if f.name not in ['download_summary.json', 'wikipedia_articles_list.json']]
        
        logger.info(f"Converting {len(json_files)} articles to text format...")
        
        for json_file in json_files:
            try:
                with open(json_file, 'r', encoding='utf-8') as f:
                    article_data = json.load(f)
                
                # Create text file
                text_file = text_corpus_dir / f"{json_file.stem}.txt"
                
                # Format article content
                content = f"""Title: {article_data['title']}
URL: {article_data['url']}
Word Count: {article_data['word_count']}

{article_data['full_content']}
"""
                
                with open(text_file, 'w', encoding='utf-8') as f:
                    f.write(content)
                    
            except Exception as e:
                logger.error(f"Failed to convert {json_file}: {e}")
        
        logger.info(f"Text corpus created at: {text_corpus_dir}")
        return text_corpus_dir
    
    async def create_frames_knowledge_base(
        self, 
        kb_name: str = "frames_wikipedia_kb",
        chunk_size: int = 1000,
        chunk_overlap: int = 200,
        vector_db_type: str = "faiss"
    ) -> KnowledgeBase:
        """
        Create FRAMES knowledge base from downloaded Wikipedia articles
        
        Args:
            kb_name: Name for the knowledge base
            chunk_size: Size of text chunks
            chunk_overlap: Overlap between chunks
            vector_db_type: Vector database type
            
        Returns:
            Initialized KnowledgeBase instance
        """
        logger.info(f"Creating FRAMES knowledge base: {kb_name}")
        
        # Create text corpus if it doesn't exist
        text_corpus_dir = self.output_dir / "text_corpus"
        if not text_corpus_dir.exists():
            text_corpus_dir = self.create_text_corpus()
        
        # Count available articles
        text_files = list(text_corpus_dir.glob("*.txt"))
        logger.info(f"Creating KB from {len(text_files)} Wikipedia articles")
        
        # Create knowledge base
        kb = KnowledgeBase(
            name=kb_name,
            description=f"Official FRAMES benchmark Wikipedia corpus ({len(text_files)} articles)",
            source_paths=[str(text_corpus_dir / "*.txt")],
            vector_db_type=vector_db_type,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            enable_reranking=True,
            enable_query_rewriting=True,
            search_type="hybrid",
            tags=["frames", "benchmark", "wikipedia", "official"]
        )
        
        # Initialize the KB (this will process all the documents)
        await kb.initialize()
        
        logger.info(f"FRAMES knowledge base '{kb_name}' created successfully")
        logger.info(f"Articles processed: {len(text_files)}")
        logger.info(f"Chunk size: {chunk_size}, Overlap: {chunk_overlap}")
        
        return kb

async def main():
    """Main function to download FRAMES Wikipedia corpus and create knowledge base"""
    import argparse
    
    parser = argparse.ArgumentParser(description="Build FRAMES benchmark knowledge base")
    parser.add_argument("--benchmark-file", default="frames_benchmark.tsv", help="FRAMES benchmark file")
    parser.add_argument("--output-dir", default="frames_wikipedia_corpus", help="Output directory")
    parser.add_argument("--max-articles", type=int, help="Maximum articles to download (for testing)")
    parser.add_argument("--delay", type=float, default=1.0, help="Delay between API requests")
    parser.add_argument("--create-kb", action="store_true", help="Create knowledge base after download")
    parser.add_argument("--kb-name", default="frames_wikipedia_kb", help="Knowledge base name")
    parser.add_argument("--verbose", action="store_true", help="Enable verbose logging")
    
    args = parser.parse_args()
    
    if args.verbose:
        logging.getLogger().setLevel(logging.INFO)
    
    try:
        # Initialize builder
        builder = FramesKnowledgeBuilder(
            benchmark_file=args.benchmark_file,
            output_dir=args.output_dir,
            delay_between_requests=args.delay
        )
        
        # Download articles
        logger.info("🚀 Starting FRAMES Wikipedia corpus download...")
        downloaded_articles = await builder.download_all_articles(max_articles=args.max_articles)
        
        # Create text corpus
        logger.info("📝 Creating text corpus...")
        text_corpus_dir = builder.create_text_corpus()
        
        # Create knowledge base if requested
        if args.create_kb:
            logger.info("🏗️ Creating FRAMES knowledge base...")
            kb = await builder.create_frames_knowledge_base(kb_name=args.kb_name)
            logger.info(f"✅ FRAMES knowledge base '{kb.name}' ready for evaluation!")
        
        logger.info("✅ FRAMES corpus download completed!")
        logger.info(f"📊 Articles downloaded: {len(downloaded_articles)}")
        logger.info(f"📁 Corpus location: {text_corpus_dir}")
        
        if args.create_kb:
            logger.info("🎯 Ready to run FRAMES evaluation with official knowledge base!")
        else:
            logger.info("💡 Run with --create-kb to build the knowledge base for evaluation")
        
    except Exception as e:
        logger.error(f"❌ Failed to build FRAMES corpus: {e}")
        import traceback
        traceback.print_exc()
        return 1
    
    return 0

if __name__ == "__main__":
    exit_code = asyncio.run(main())
    sys.exit(exit_code)



