"""
AgentFlow SDK - Knowledge Bases

Creating, managing, and searching knowledge bases.
Demonstrates how to integrate knowledge bases with agents.
"""

import asyncio
import agentflow as af


async def main():
    af.Client(endpoint="http://localhost:8000")
    
    # =========================================================================
    # LIST KNOWLEDGE BASES
    # =========================================================================
    
    print("=" * 70)
    print("LISTING KNOWLEDGE BASES")
    print("=" * 70)
    
    # List all available knowledge bases
    all_kbs = await af.KnowledgeBase.list()
    print(f"Found {len(all_kbs)} knowledge bases:")
    for kb in all_kbs:
        print(f"  - {kb.name} (ID: {kb.id})")
        print(f"    Files: {kb.file_count}, Chunks: {kb.chunk_count}")
    
    # =========================================================================
    # GET A KNOWLEDGE BASE
    # =========================================================================
    
    print("\n" + "=" * 70)
    print("GETTING A KNOWLEDGE BASE")
    print("=" * 70)
    
    if all_kbs:
        # Get by name or ID
        kb = await af.KnowledgeBase.get(all_kbs[0].name)
        print(f"Retrieved: {kb.name}")
        print(f"  Description: {kb.description}")
        print(f"  Tags: {kb.tags}")
        print(f"  File count: {kb.file_count}")
        print(f"  Chunk count: {kb.chunk_count}")
        
        # Get detailed stats
        stats = await kb.get_stats()
        print(f"  Stats: {stats}")
    else:
        print("No knowledge bases found. Create one first!")
        kb = None
    
    # =========================================================================
    # SEARCH A KNOWLEDGE BASE
    # =========================================================================
    
    print("\n" + "=" * 70)
    print("SEARCHING A KNOWLEDGE BASE")
    print("=" * 70)
    
    if kb:
        # Basic search
        results = await kb.search(
            query="What are the main features?",
            limit=5,
        )
        
        print(f"Found {len(results)} results:")
        for i, result in enumerate(results, 1):
            print(f"\n  Result {i} (score: {result.score:.3f}):")
            print(f"    Source: {result.source_file}")
            print(f"    Content: {result.content[:150]}...")
        
        # Advanced search with options
        print("\n--- Advanced Search ---")
        results = await kb.search(
            query="How does the system work?",
            limit=3,
            search_type="hybrid",  # semantic, keyword, or hybrid
            similarity_threshold=0.2,
            enable_mmr=True,  # Maximal Marginal Relevance for diversity
            mmr_lambda=0.7,  # Balance: 1.0=relevance, 0.0=diversity
        )
        
        print(f"Found {len(results)} results with hybrid search:")
        for result in results:
            print(f"  - Score: {result.score:.3f} | {result.content[:80]}...")
    
    # =========================================================================
    # REGISTER KB WITH AGENT
    # =========================================================================
    
    print("\n" + "=" * 70)
    print("REGISTERING KB WITH AGENT")
    print("=" * 70)
    
    # Create an agent
    agent = await af.Agent.create(
        name="KBDemoAgent",
        system_prompt="You are a helpful assistant with access to company knowledge bases.",
    )
    print(f"Created agent: {agent.name}")
    
    if kb:
        # Register the knowledge base with the agent
        await agent.register_knowledge_base(kb)
        print(f"Registered '{kb.name}' with agent")
        
        # List agent's knowledge bases
        agent_kbs = await agent.list_knowledge_bases()
        print(f"Agent has {len(agent_kbs)} knowledge bases:")
        for akb in agent_kbs:
            print(f"  - {akb.name}")
        
        # Search through the agent's KB
        print("\n--- Searching via Agent ---")
        results = await agent.search_knowledge_base(
            kb_name=kb.name,
            query="main features",
            limit=3,
        )
        print(f"Found {len(results)} results via agent")
        
        # Unregister the KB
        await agent.unregister_knowledge_base(kb)
        print(f"Unregistered '{kb.name}' from agent")
    
    # =========================================================================
    # UPDATE KNOWLEDGE BASE
    # =========================================================================
    
    print("\n" + "=" * 70)
    print("UPDATING KNOWLEDGE BASE")
    print("=" * 70)
    
    if kb:
        # Update KB properties
        await kb.update(
            description="Updated description for the knowledge base",
            tags=["updated", "demo"],
        )
        print(f"Updated KB description and tags")
        
        # Get files in KB
        files = await kb.get_files()
        print(f"KB contains {len(files)} files:")
        for f in files[:5]:  # Show first 5
            print(f"  - {f.get('filename', f.get('document_id', 'unknown'))}")
        
        # Get documents
        docs = await kb.get_documents()
        print(f"KB contains {len(docs)} documents")
    
    # =========================================================================
    # USING KB ALIAS
    # =========================================================================
    
    print("\n" + "=" * 70)
    print("USING KB ALIAS (SHORT NAME)")
    print("=" * 70)
    
    # af.KB is an alias for af.KnowledgeBase
    kbs_via_alias = await af.KB.list()
    print(f"Listed {len(kbs_via_alias)} KBs using af.KB alias")
    
    # =========================================================================
    # CREATE KB FROM URL (if supported)
    # =========================================================================
    
    print("\n" + "=" * 70)
    print("CREATE KB FROM URL")
    print("=" * 70)
    
    # Note: This requires the URL crawling feature to be enabled
    # Uncomment to test:
    # 
    # new_kb = await af.KnowledgeBase.create_from_url(
    #     name="Docs KB",
    #     url="https://example.com/docs",
    #     description="Documentation from website",
    # )
    # print(f"Created KB from URL: {new_kb.name}")
    # await new_kb.delete()
    
    print("URL-based KB creation available via:")
    print("  await af.KnowledgeBase.create_from_url(name='...', url='...')")
    
    # =========================================================================
    # CLEANUP
    # =========================================================================
    
    print("\n" + "=" * 70)
    print("CLEANUP")
    print("=" * 70)
    
    await agent.delete()
    print("Deleted demo agent")


if __name__ == "__main__":
    asyncio.run(main())

