---
description: Look up supported map boundary datasets, versions, region identities and coverage before selecting geographic regions.
agents: []
tags:
  - geography
  - references
---

# Map geography references

This skill is a lookup index, not a map authoring specification. Load the assigned `map` artifact specification for its authoring contract.

List the support files to find the generated boundary manifest, then read that manifest for exact dataset IDs, versions, source provenance and coverage. Search support files for a supplied place name; the normal search returns at most 20 matching lines. Read the matching dataset reference to distinguish regions with the same name and verify parent IDs. Use exact IDs and versions; never infer an ID from a name, abbreviation, viewport or another dataset.

Only listed coverage is available. Do not imply that every country has state/province/county geometry. Geometry references identify immutable bundled data, not arbitrary remote URLs. This index does not geocode locations or supply missing coordinates. Supplied custom geometry uses the artifact specification's separate authorized-data contract.
