"""
OASIS Agent Profile Generator
Converts Zep graph entities into Agent Profile format required by the OASIS simulation platform

Optimizations:
1. Uses Zep search to enrich node information
2. Optimized prompts for detailed persona generation
3. Distinguishes individual entities from group/institutional entities
"""

import json
import random
import time
from typing import Dict, Any, List, Optional
from dataclasses import dataclass, field
from datetime import datetime

from openai import OpenAI
from zep_cloud.client import Zep

from ..config import Config
from ..utils.logger import get_logger
from ..utils.json_repair import repair_truncated_json
from ..utils.retry import call_with_retry, is_transient_error
from .ontology_generator import normalize_entity_kind
from .zep_entity_reader import EntityNode, ZepEntityReader

logger = get_logger('mirofish.oasis_profile')


def entity_kinds_from_ontology(ontology: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """Map each ontology entity type name to its kind, skipping types without a valid one."""
    kinds: Dict[str, str] = {}
    for entity_def in (ontology or {}).get("entity_types", []) or []:
        name = entity_def.get("name") if isinstance(entity_def, dict) else None
        kind = normalize_entity_kind(entity_def.get("kind")) if name else None
        if name and kind:
            kinds[name] = kind
    return kinds


@dataclass
class OasisAgentProfile:
    """OASIS Agent Profile data structure"""
    # Common fields
    user_id: int
    user_name: str
    name: str
    bio: str
    persona: str
    
    # Optional fields - Reddit style
    karma: int = 1000
    
    # Optional fields - Twitter style
    friend_count: int = 100
    follower_count: int = 150
    statuses_count: int = 500
    
    # Additional persona information
    age: Optional[int] = None
    gender: Optional[str] = None
    mbti: Optional[str] = None
    country: Optional[str] = None
    profession: Optional[str] = None
    interested_topics: List[str] = field(default_factory=list)
    
    # Source entity information
    source_entity_uuid: Optional[str] = None
    source_entity_type: Optional[str] = None
    
    created_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d"))
    
    def to_reddit_format(self) -> Dict[str, Any]:
        """Convert to Reddit platform format"""
        profile = {
            "user_id": self.user_id,
            "username": self.user_name,  # OASIS library requires field name 'username' (no underscore)
            "name": self.name,
            "bio": self.bio,
            "persona": self.persona,
            "karma": self.karma,
            "created_at": self.created_at,
        }

        # Add additional persona info if available
        if self.age:
            profile["age"] = self.age
        if self.gender:
            profile["gender"] = self.gender
        if self.mbti:
            profile["mbti"] = self.mbti
        if self.country:
            profile["country"] = self.country
        if self.profession:
            profile["profession"] = self.profession
        if self.interested_topics:
            profile["interested_topics"] = self.interested_topics
        
        return profile
    
    def to_twitter_format(self) -> Dict[str, Any]:
        """Convert to Twitter platform format"""
        profile = {
            "user_id": self.user_id,
            "username": self.user_name,  # OASIS library requires field name 'username' (no underscore)
            "name": self.name,
            "bio": self.bio,
            "persona": self.persona,
            "friend_count": self.friend_count,
            "follower_count": self.follower_count,
            "statuses_count": self.statuses_count,
            "created_at": self.created_at,
        }

        # Add additional persona info
        if self.age:
            profile["age"] = self.age
        if self.gender:
            profile["gender"] = self.gender
        if self.mbti:
            profile["mbti"] = self.mbti
        if self.country:
            profile["country"] = self.country
        if self.profession:
            profile["profession"] = self.profession
        if self.interested_topics:
            profile["interested_topics"] = self.interested_topics
        
        return profile
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to full dictionary format"""
        return {
            "user_id": self.user_id,
            "user_name": self.user_name,
            "name": self.name,
            "bio": self.bio,
            "persona": self.persona,
            "karma": self.karma,
            "friend_count": self.friend_count,
            "follower_count": self.follower_count,
            "statuses_count": self.statuses_count,
            "age": self.age,
            "gender": self.gender,
            "mbti": self.mbti,
            "country": self.country,
            "profession": self.profession,
            "interested_topics": self.interested_topics,
            "source_entity_uuid": self.source_entity_uuid,
            "source_entity_type": self.source_entity_type,
            "created_at": self.created_at,
        }


class OasisProfileGenerator:
    """
    OASIS Profile Generator

    Converts Zep graph entities into Agent Profiles for OASIS simulation

    Features:
    1. Uses Zep graph search for richer context
    2. Generates detailed personas (consumer behavior, brand preferences, marketing response traits)
    3. Distinguishes individual consumer entities from brand/institutional entities
    """

    # MBTI type list
    MBTI_TYPES = [
        "INTJ", "INTP", "ENTJ", "ENTP",
        "INFJ", "INFP", "ENFJ", "ENFP",
        "ISTJ", "ISFJ", "ESTJ", "ESFJ",
        "ISTP", "ISFP", "ESTP", "ESFP"
    ]

    # Common countries list
    COUNTRIES = [
        "China", "US", "UK", "Japan", "Germany", "France",
        "Canada", "Australia", "Brazil", "India", "South Korea"
    ]

    # Individual entity types (generate specific consumer personas)
    INDIVIDUAL_ENTITY_TYPES = [
        "youngconsumer", "pricesensitiveshopper", "brandloyalist",
        "earlyadopter", "parentconsumer", "premiumbuyer",
        "influencer", "industryanalyst", "person"
    ]

    # Group/institutional entity types (generate brand/org account personas)
    GROUP_ENTITY_TYPES = [
        "competitorbrand", "retailchannel", "marketingagency",
        "industrypress", "company", "organization", "mediaoutlet",
        "institution", "group", "community"
    ]
    
    LLM_TIMEOUT_SECONDS = 120.0
    ZEP_SEARCH_TIMEOUT_SECONDS = 30.0
    MAX_PARALLEL_PROFILES = 20

    def __init__(
        self, 
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model_name: Optional[str] = None,
        zep_api_key: Optional[str] = None,
        graph_id: Optional[str] = None,
        entity_kinds: Optional[Dict[str, str]] = None
    ):
        # Kind per entity type, from the project's ontology. The ontology invents
        # type names per brief, so the fixed lists above can't classify them.
        self.entity_kinds = {
            name.lower(): kind for name, kind in (entity_kinds or {}).items()
        }
        self.api_key = api_key or Config.LLM_API_KEY
        self.base_url = base_url or Config.LLM_BASE_URL
        self.model_name = model_name or Config.LLM_MODEL_NAME
        
        if not self.api_key:
            raise ValueError("LLM_API_KEY not configured")
        
        # Explicit timeout, and no SDK-level retries: _generate_profile_with_llm
        # already retries, so stacking both multiplies a hung call.
        self.client = OpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=self.LLM_TIMEOUT_SECONDS,
            max_retries=0,
        )
        
        # Zep client for enriched context retrieval
        self.zep_api_key = zep_api_key or Config.ZEP_API_KEY
        self.zep_client = None
        self.graph_id = graph_id

        if self.zep_api_key:
            try:
                self.zep_client = Zep(api_key=self.zep_api_key)
            except Exception as e:
                logger.warning(f"Zep client initialization failed: {e}")
    
    def generate_profile_from_entity(
        self,
        entity: EntityNode,
        user_id: int,
        use_llm: bool = True
    ) -> OasisAgentProfile:
        """
        Generate OASIS Agent Profile from a Zep entity

        Args:
            entity: Zep entity node
            user_id: User ID (for OASIS)
            use_llm: Whether to use LLM for detailed persona generation

        Returns:
            OasisAgentProfile
        """
        entity_type = entity.get_entity_type() or "Entity"

        # Basic information
        name = entity.name
        user_name = self._generate_username(name)

        # Build context information
        context = self._build_entity_context(entity)
        
        if use_llm:
            # Use LLM for detailed persona generation
            profile_data = self._generate_profile_with_llm(
                entity_name=name,
                entity_type=entity_type,
                entity_summary=entity.summary,
                entity_attributes=entity.attributes,
                context=context
            )
        else:
            # Use rule-based basic persona generation
            profile_data = self._generate_profile_rule_based(
                entity_name=name,
                entity_type=entity_type,
                entity_summary=entity.summary,
                entity_attributes=entity.attributes
            )
        
        # Normalize interested_topics: the LLM sometimes returns a comma-joined
        # string instead of a list, which would break the profile files OASIS
        # consumes.
        topics = profile_data.get("interested_topics", [])
        if isinstance(topics, str):
            topics = [t.strip() for t in topics.split(',') if t.strip()]
        elif not isinstance(topics, list):
            topics = []

        return OasisAgentProfile(
            user_id=user_id,
            user_name=user_name,
            name=name,
            bio=profile_data.get("bio", f"{entity_type}: {name}"),
            persona=profile_data.get("persona", entity.summary or f"A {entity_type} named {name}."),
            karma=profile_data.get("karma", random.randint(500, 5000)),
            friend_count=profile_data.get("friend_count", random.randint(50, 500)),
            follower_count=profile_data.get("follower_count", random.randint(100, 1000)),
            statuses_count=profile_data.get("statuses_count", random.randint(100, 2000)),
            age=profile_data.get("age"),
            gender=profile_data.get("gender"),
            mbti=profile_data.get("mbti"),
            country=profile_data.get("country"),
            profession=profile_data.get("profession"),
            interested_topics=topics,
            source_entity_uuid=entity.uuid,
            source_entity_type=entity_type,
        )
    
    def _generate_username(self, name: str) -> str:
        """Generate username"""
        # Remove special characters, convert to lowercase
        username = name.lower().replace(" ", "_")
        username = ''.join(c for c in username if c.isalnum() or c == '_')
        
        # Add random suffix to avoid duplicates
        suffix = random.randint(100, 999)
        return f"{username}_{suffix}"
    
    def _search_zep_for_entity(self, entity: EntityNode) -> Dict[str, Any]:
        """
        Use Zep graph hybrid search to get rich information about an entity

        Zep doesn't have a built-in hybrid search interface, so we search edges and nodes
        separately then merge results. Uses parallel requests for efficiency.

        Args:
            entity: Entity node object

        Returns:
            Dict containing facts, node_summaries, context
        """
        import concurrent.futures
        
        if not self.zep_client:
            return {"facts": [], "node_summaries": [], "context": ""}
        
        entity_name = entity.name
        
        results = {
            "facts": [],
            "node_summaries": [],
            "context": ""
        }
        
        # Must have graph_id to perform search
        if not self.graph_id:
            logger.debug(f"Skipping Zep search: graph_id not set")
            return results

        comprehensive_query = f"All information about {entity_name}: activities, events, relationships, background, and market behavior"
        
        def search(scope: str, limit: int):
            try:
                return call_with_retry(
                    self.zep_client.graph.search,
                    query=comprehensive_query,
                    graph_id=self.graph_id,
                    limit=limit,
                    scope=scope,
                    reranker="rrf",
                    max_retries=2,
                    initial_delay=2.0,
                    description=f"Zep {scope} search",
                )
            except Exception as e:  # noqa: BLE001 - context enrichment is best-effort
                logger.debug(f"Zep {scope} search failed: {e}")
                return None
        
        try:
            # Execute edges and nodes search in parallel. Not a `with` block:
            # its implicit shutdown(wait=True) would block past the timeout.
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
            try:
                edge_future = executor.submit(search, "edges", 30)
                node_future = executor.submit(search, "nodes", 20)
                deadline = time.monotonic() + self.ZEP_SEARCH_TIMEOUT_SECONDS
                edge_result = edge_future.result(timeout=self.ZEP_SEARCH_TIMEOUT_SECONDS)
                node_result = node_future.result(timeout=max(0.0, deadline - time.monotonic()))
            finally:
                executor.shutdown(wait=False, cancel_futures=True)

            # Process edge search results
            all_facts = set()
            if edge_result and hasattr(edge_result, 'edges') and edge_result.edges:
                for edge in edge_result.edges:
                    if hasattr(edge, 'fact') and edge.fact:
                        all_facts.add(edge.fact)
            results["facts"] = list(all_facts)

            # Process node search results
            all_summaries = set()
            if node_result and hasattr(node_result, 'nodes') and node_result.nodes:
                for node in node_result.nodes:
                    if hasattr(node, 'summary') and node.summary:
                        all_summaries.add(node.summary)
                    if hasattr(node, 'name') and node.name and node.name != entity_name:
                        all_summaries.add(f"Related entity: {node.name}")
            results["node_summaries"] = list(all_summaries)
            
            # Build comprehensive context
            context_parts = []
            if results["facts"]:
                context_parts.append("Facts:\n" + "\n".join(f"- {f}" for f in results["facts"][:20]))
            if results["node_summaries"]:
                context_parts.append("Related entities:\n" + "\n".join(f"- {s}" for s in results["node_summaries"][:10]))
            results["context"] = "\n\n".join(context_parts)

            logger.info(f"Zep hybrid search complete: {entity_name}, retrieved {len(results['facts'])} facts, {len(results['node_summaries'])} related nodes")

        except concurrent.futures.TimeoutError:
            logger.warning(f"Zep search timeout ({entity_name})")
        except Exception as e:
            logger.warning(f"Zep search failed ({entity_name}): {e}")
        
        return results
    
    def _build_entity_context(self, entity: EntityNode) -> str:
        """
        Build complete context information for an entity

        Includes:
        1. Entity edge information (facts)
        2. Related node details
        3. Enriched information from Zep hybrid search
        """
        context_parts = []
        
        # 1. Add entity attribute information
        if entity.attributes:
            attrs = []
            for key, value in entity.attributes.items():
                if value and str(value).strip():
                    attrs.append(f"- {key}: {value}")
            if attrs:
                context_parts.append("### Entity Attributes\n" + "\n".join(attrs))

        # 2. Add related edge information (facts/relationships)
        existing_facts = set()
        if entity.related_edges:
            relationships = []
            for edge in entity.related_edges:  # No limit on count
                fact = edge.get("fact", "")
                edge_name = edge.get("edge_name", "")
                direction = edge.get("direction", "")
                
                if fact:
                    relationships.append(f"- {fact}")
                    existing_facts.add(fact)
                elif edge_name:
                    if direction == "outgoing":
                        relationships.append(f"- {entity.name} --[{edge_name}]--> (related entity)")
                    else:
                        relationships.append(f"- (related entity) --[{edge_name}]--> {entity.name}")
            
            if relationships:
                context_parts.append("### Related Facts and Relationships\n" + "\n".join(relationships))

        # 3. Add related node details
        if entity.related_nodes:
            related_info = []
            for node in entity.related_nodes:  # No limit on count
                node_name = node.get("name", "")
                node_labels = node.get("labels", [])
                node_summary = node.get("summary", "")
                
                # Filter out default labels
                custom_labels = [l for l in node_labels if l not in ["Entity", "Node"]]
                label_str = f" ({', '.join(custom_labels)})" if custom_labels else ""
                
                if node_summary:
                    related_info.append(f"- **{node_name}**{label_str}: {node_summary}")
                else:
                    related_info.append(f"- **{node_name}**{label_str}")
            
            if related_info:
                context_parts.append("### Related Entity Information\n" + "\n".join(related_info))

        # 4. Use Zep hybrid search for enriched information
        zep_results = self._search_zep_for_entity(entity)
        
        if zep_results.get("facts"):
            # Deduplicate: exclude already existing facts
            new_facts = [f for f in zep_results["facts"] if f not in existing_facts]
            if new_facts:
                context_parts.append("### Zep Retrieved Facts\n" + "\n".join(f"- {f}" for f in new_facts[:15]))

        if zep_results.get("node_summaries"):
            context_parts.append("### Zep Retrieved Related Nodes\n" + "\n".join(f"- {s}" for s in zep_results["node_summaries"][:10]))
        
        return "\n\n".join(context_parts)
    
    def _is_individual_entity(self, entity_type: str) -> bool:
        """Check if this is an individual-type entity: the ontology's kind first, then the fixed list"""
        kind = self.entity_kinds.get(entity_type.lower())
        if kind:
            return kind == "individual"
        return entity_type.lower() in self.INDIVIDUAL_ENTITY_TYPES

    def _is_group_entity(self, entity_type: str) -> bool:
        """Check if this is a group/institutional-type entity"""
        return entity_type.lower() in self.GROUP_ENTITY_TYPES
    
    def _generate_profile_with_llm(
        self,
        entity_name: str,
        entity_type: str,
        entity_summary: str,
        entity_attributes: Dict[str, Any],
        context: str
    ) -> Dict[str, Any]:
        """
        Use LLM to generate detailed persona

        Distinguishes by entity type:
        - Individual entities: Generate specific consumer/person profiles
        - Group/institutional entities: Generate brand/org account profiles
        """
        
        is_individual = self._is_individual_entity(entity_type)
        
        if is_individual:
            prompt = self._build_individual_persona_prompt(
                entity_name, entity_type, entity_summary, entity_attributes, context
            )
        else:
            prompt = self._build_group_persona_prompt(
                entity_name, entity_type, entity_summary, entity_attributes, context
            )

        # Try multiple times until success or max retries
        max_attempts = 3
        last_error = None
        
        for attempt in range(max_attempts):
            try:
                response = self.client.chat.completions.create(
                    model=self.model_name,
                    messages=[
                        {"role": "system", "content": self._get_system_prompt(is_individual)},
                        {"role": "user", "content": prompt}
                    ],
                    response_format={"type": "json_object"},
                    temperature=0.7 - (attempt * 0.1)  # Lower temperature on each retry
                    # No max_tokens set, let LLM generate freely
                )

                content = response.choices[0].message.content or ""

                # Check if truncated (finish_reason is not 'stop')
                finish_reason = response.choices[0].finish_reason
                if finish_reason == 'length':
                    logger.warning(f"LLM output truncated (attempt {attempt+1}), attempting fix...")
                    content = repair_truncated_json(content)

                # Try to parse JSON
                try:
                    result = json.loads(content)
                    
                    # Validate required fields
                    if "bio" not in result or not result["bio"]:
                        result["bio"] = entity_summary[:200] if entity_summary else f"{entity_type}: {entity_name}"
                    if "persona" not in result or not result["persona"]:
                        result["persona"] = entity_summary or f"{entity_name} is a {entity_type}."
                    
                    return result
                    
                except json.JSONDecodeError as je:
                    logger.warning(f"JSON parse failed (attempt {attempt+1}): {str(je)[:80]}")

                    # Try to fix JSON
                    result = self._try_fix_json(content, entity_name, entity_type, entity_summary)
                    if result.get("_fixed"):
                        del result["_fixed"]
                        return result
                    
                    last_error = je
                    
            except Exception as e:
                logger.warning(f"LLM call failed (attempt {attempt+1}): {str(e)[:80]}")
                last_error = e
                if not is_transient_error(e):
                    break  # auth/config/bad-request errors won't fix themselves
                time.sleep(1 * (attempt + 1))

        logger.warning(f"LLM persona generation failed ({max_attempts} attempts): {last_error}, using rule-based generation")
        return self._generate_profile_rule_based(
            entity_name, entity_type, entity_summary, entity_attributes
        )
    
    def _try_fix_json(self, content: str, entity_name: str, entity_type: str, entity_summary: str = "") -> Dict[str, Any]:
        """Try to fix corrupted JSON"""
        import re
        
        # 1. First try to fix truncation
        content = repair_truncated_json(content)
        
        # 2. Try to extract JSON portion
        json_match = re.search(r'\{[\s\S]*\}', content)
        if json_match:
            json_str = json_match.group()
            
            # 3. Handle newline issues in strings
            def fix_string_newlines(match):
                s = match.group(0)
                s = s.replace('\n', ' ').replace('\r', ' ')
                s = re.sub(r'\s+', ' ', s)
                return s

            # Match JSON string values
            json_str = re.sub(r'"[^"\\]*(?:\\.[^"\\]*)*"', fix_string_newlines, json_str)
            
            # 4. Try to parse
            try:
                result = json.loads(json_str)
                result["_fixed"] = True
                return result
            except json.JSONDecodeError as e:
                # 5. If still failing, try more aggressive fix
                try:
                    # Remove all control characters
                    json_str = re.sub(r'[\x00-\x1f\x7f-\x9f]', ' ', json_str)
                    # Replace all consecutive whitespace
                    json_str = re.sub(r'\s+', ' ', json_str)
                    result = json.loads(json_str)
                    result["_fixed"] = True
                    return result
                except:
                    pass
        
        # 6. Try to extract partial information from content
        bio_match = re.search(r'"bio"\s*:\s*"([^"]*)"', content)
        persona_match = re.search(r'"persona"\s*:\s*"([^"]*)', content)  # May be truncated
        
        bio = bio_match.group(1) if bio_match else (entity_summary[:200] if entity_summary else f"{entity_type}: {entity_name}")
        persona = persona_match.group(1) if persona_match else (entity_summary or f"{entity_name} is a {entity_type}.")

        # If meaningful content was extracted, mark as fixed
        if bio_match or persona_match:
            logger.info(f"Extracted partial information from corrupted JSON")
            return {
                "bio": bio,
                "persona": persona,
                "_fixed": True
            }
        
        # 7. Complete failure, return basic structure
        logger.warning(f"JSON fix failed, returning basic structure")
        return {
            "bio": entity_summary[:200] if entity_summary else f"{entity_type}: {entity_name}",
            "persona": entity_summary or f"{entity_name} is a {entity_type}."
        }
    
    def _get_system_prompt(self, is_individual: bool) -> str:
        """Get system prompt"""
        base_prompt = "You are a consumer profile and market participant profile generation expert for marketing campaign audience simulation. Generate detailed, realistic personas that accurately reflect real-world consumer behavior and market dynamics. You must return valid JSON format. All string values must not contain unescaped newline characters. Use English."
        return base_prompt
    
    def _build_individual_persona_prompt(
        self,
        entity_name: str,
        entity_type: str,
        entity_summary: str,
        entity_attributes: Dict[str, Any],
        context: str
    ) -> str:
        """Build detailed persona prompt for individual/consumer entities"""

        attrs_str = json.dumps(entity_attributes, ensure_ascii=False) if entity_attributes else "None"
        context_str = context[:3000] if context else "No additional context"

        return f"""Generate a detailed consumer/market participant persona for marketing campaign simulation.

Entity Name: {entity_name}
Entity Type: {entity_type}
Entity Summary: {entity_summary}
Entity Attributes: {attrs_str}

Context Information:
{context_str}

Generate JSON with the following fields:

1. bio: Social media bio, ~200 characters
2. persona: Detailed persona description (~2000 characters, plain text), must include:
   - Basic information (age, occupation, education background, location)
   - Consumer behavior & media habits (purchase frequency, preferred shopping channels, media consumption, brand discovery methods)
   - Brand attitude & purchase preferences (what drives purchase decisions, what causes brand switching, price sensitivity level, quality vs value orientation)
   - Consumer experience (past brand experiences, product pain points, word-of-mouth behavior, review habits)
   - Marketing response traits (how they respond to emotional appeals, promotions/discounts, influencer endorsements, social proof, FOMO tactics)
   - Personality traits (MBTI type, core personality, how they express opinions about products)
   - Personal memory (important context about this individual's relationship to the market/brands, and their existing actions and reactions)
3. age: Age as integer
4. gender: Must be English: "male" or "female"
5. mbti: MBTI type (e.g., INTJ, ENFP)
6. country: Country name
7. profession: Profession/occupation
8. interested_topics: Array of interested topics

Important:
- All field values must be strings or numbers, no newline characters
- persona must be a coherent text description
- Use English
- Content must be consistent with entity information
- age must be a valid integer, gender must be "male" or "female"
"""

    def _build_group_persona_prompt(
        self,
        entity_name: str,
        entity_type: str,
        entity_summary: str,
        entity_attributes: Dict[str, Any],
        context: str
    ) -> str:
        """Build detailed persona prompt for brand/institutional entities"""

        attrs_str = json.dumps(entity_attributes, ensure_ascii=False) if entity_attributes else "None"
        context_str = context[:3000] if context else "No additional context"

        return f"""Generate a detailed brand/institutional social media account persona for marketing campaign simulation.

Entity Name: {entity_name}
Entity Type: {entity_type}
Entity Summary: {entity_summary}
Entity Attributes: {attrs_str}

Context Information:
{context_str}

Generate JSON with the following fields:

1. bio: Official account bio, ~200 characters, professional and appropriate
2. persona: Detailed account persona description (~2000 characters, plain text), must include:
   - Brand/org basic information (official name, nature, founding background, core mission)
   - Brand positioning (target market, unique value proposition, competitive differentiation)
   - Marketing tone & voice (language style, preferred expressions, topics to avoid, brand personality)
   - Content strategy (content types, posting frequency, active time periods, campaign approach)
   - Competitive response patterns (how they respond to competitor moves, market disruptions, negative press)
   - Audience engagement (how they interact with consumers, handle complaints, leverage user-generated content)
   - Brand memory (important context about this brand/org's relationship to the market, existing campaigns, and market reactions)
3. age: Fixed at 30 (virtual age for institutional accounts)
4. gender: Fixed at "other" (institutional accounts use "other" for non-personal)
5. mbti: MBTI type to describe account style, e.g., ISTJ for disciplined and conservative
6. country: Country name
7. profession: Institutional function description
8. interested_topics: Array of focus areas

Important:
- All field values must be strings or numbers, no null values
- persona must be a coherent text description, no newline characters
- Use English
- age must be integer 30, gender must be string "other"
- Institutional account voice must match its brand positioning"""
    
    def _generate_profile_rule_based(
        self,
        entity_name: str,
        entity_type: str,
        entity_summary: str,
        entity_attributes: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Use rules to generate basic persona"""

        entity_type_lower = entity_type.lower()

        if entity_type_lower in ["youngconsumer", "earlyadopter"]:
            return {
                "bio": f"Trend-savvy consumer always looking for the next big thing.",
                "persona": f"{entity_name} is a {entity_type.lower()} who actively follows brands on social media, tries new products early, and shares reviews with their network. They are influenced by social proof and influencer recommendations.",
                "age": random.randint(18, 30),
                "gender": random.choice(["male", "female"]),
                "mbti": random.choice(["ENFP", "ENTP", "ESFP", "ESTP"]),
                "country": random.choice(self.COUNTRIES),
                "profession": "Young Professional",
                "interested_topics": ["New Products", "Trending Brands", "Social Media", "Tech"],
            }

        elif entity_type_lower in ["pricesensitiveshopper", "parentconsumer"]:
            return {
                "bio": f"Smart shopper focused on value and practical purchases.",
                "persona": f"{entity_name} is a {entity_type.lower()} who carefully compares prices and reads reviews before making purchase decisions. They are responsive to promotions, coupons, and value-for-money messaging but skeptical of hype.",
                "age": random.randint(28, 50),
                "gender": random.choice(["male", "female"]),
                "mbti": random.choice(["ISTJ", "ISFJ", "ESTJ", "ESFJ"]),
                "country": random.choice(self.COUNTRIES),
                "profession": entity_attributes.get("occupation", "Consumer"),
                "interested_topics": ["Deals & Promotions", "Product Reviews", "Budget Shopping", "Family"],
            }

        elif entity_type_lower == "brandloyalist":
            return {
                "bio": f"Loyal customer and brand advocate.",
                "persona": f"{entity_name} is a brand loyalist with strong existing brand preferences. They tend to defend their preferred brands, are resistant to switching, and actively recommend products they trust to friends and family.",
                "age": random.randint(25, 55),
                "gender": random.choice(["male", "female"]),
                "mbti": random.choice(["ISFJ", "ISTJ", "ESFJ", "ESTJ"]),
                "country": random.choice(self.COUNTRIES),
                "profession": entity_attributes.get("occupation", "Consumer"),
                "interested_topics": ["Brand Quality", "Customer Loyalty", "Product Experience"],
            }

        elif entity_type_lower == "premiumbuyer":
            return {
                "bio": f"Discerning consumer seeking premium quality and exclusivity.",
                "persona": f"{entity_name} is a premium buyer who prioritizes quality, exclusivity, and brand prestige over price. They are less influenced by discounts and more by craftsmanship, heritage, and status signals.",
                "age": random.randint(30, 60),
                "gender": random.choice(["male", "female"]),
                "mbti": random.choice(["ENTJ", "INTJ", "ENTP", "INTP"]),
                "country": random.choice(self.COUNTRIES),
                "profession": entity_attributes.get("occupation", "Executive"),
                "interested_topics": ["Luxury Brands", "Premium Products", "Exclusive Experiences"],
            }

        elif entity_type_lower == "influencer":
            return {
                "bio": f"Content creator and product reviewer with engaged following.",
                "persona": f"{entity_name} is a social media influencer who creates product reviews, unboxing content, and brand collaborations. They have significant reach and their recommendations strongly influence follower purchase decisions.",
                "age": random.randint(22, 38),
                "gender": random.choice(["male", "female"]),
                "mbti": random.choice(["ENFP", "ENFJ", "ESFP", "ENTJ"]),
                "country": random.choice(self.COUNTRIES),
                "profession": "Content Creator / Influencer",
                "interested_topics": ["Product Reviews", "Brand Partnerships", "Social Media Trends"],
            }

        elif entity_type_lower == "industryanalyst":
            return {
                "bio": f"Market analyst providing expert industry insights.",
                "persona": f"{entity_name} is an industry analyst who provides data-driven market insights, competitive analysis, and trend forecasting. Their opinions carry weight with both consumers and industry professionals.",
                "age": random.randint(35, 60),
                "gender": random.choice(["male", "female"]),
                "mbti": random.choice(["INTJ", "INTP", "ENTJ", "ENTP"]),
                "country": random.choice(self.COUNTRIES),
                "profession": "Market Analyst",
                "interested_topics": ["Market Trends", "Industry Analysis", "Consumer Behavior", "Competitive Landscape"],
            }

        elif entity_type_lower in ["competitorbrand", "company"]:
            return {
                "bio": f"Official brand account for {entity_name}.",
                "persona": f"{entity_name} is a brand account that shares product updates, marketing campaigns, and engages with consumers. The account maintains a consistent brand voice and responds strategically to market dynamics and competitor actions.",
                "age": 30,
                "gender": "other",
                "mbti": "ENTJ",
                "country": random.choice(self.COUNTRIES),
                "profession": "Brand / Company",
                "interested_topics": ["Product Launches", "Brand Marketing", "Customer Engagement", "Market Share"],
            }

        elif entity_type_lower in ["retailchannel", "marketingagency"]:
            return {
                "bio": f"Official account for {entity_name}.",
                "persona": f"{entity_name} is a {entity_type.lower()} that facilitates product distribution and marketing. The account shares promotions, product highlights, and industry updates relevant to its business partners and customers.",
                "age": 30,
                "gender": "other",
                "mbti": "ESTJ",
                "country": random.choice(self.COUNTRIES),
                "profession": entity_type,
                "interested_topics": ["Retail Trends", "Product Distribution", "Marketing Campaigns", "Consumer Insights"],
            }

        elif entity_type_lower in ["industrypress", "mediaoutlet"]:
            return {
                "bio": f"Industry publication covering market news and product reviews.",
                "persona": f"{entity_name} is an industry media outlet that covers product launches, market trends, brand strategies, and consumer behavior. The account provides balanced coverage and expert analysis.",
                "age": 30,
                "gender": "other",
                "mbti": "ISTJ",
                "country": random.choice(self.COUNTRIES),
                "profession": "Industry Press",
                "interested_topics": ["Market News", "Product Reviews", "Industry Trends", "Brand Strategy"],
            }

        elif entity_type_lower in ["organization", "institution", "group", "community"]:
            return {
                "bio": f"Official account of {entity_name}.",
                "persona": f"{entity_name} is an organizational entity that communicates positions, announcements, and engages with stakeholders on market-relevant matters.",
                "age": 30,
                "gender": "other",
                "mbti": "ISTJ",
                "country": random.choice(self.COUNTRIES),
                "profession": entity_type,
                "interested_topics": ["Industry Standards", "Consumer Advocacy", "Market Regulation"],
            }

        else:
            # Default persona
            return {
                "bio": entity_summary[:150] if entity_summary else f"{entity_type}: {entity_name}",
                "persona": entity_summary or f"{entity_name} is a {entity_type.lower()} participating in market discussions and consumer behavior.",
                "age": random.randint(25, 50),
                "gender": random.choice(["male", "female"]),
                "mbti": random.choice(self.MBTI_TYPES),
                "country": random.choice(self.COUNTRIES),
                "profession": entity_type,
                "interested_topics": ["Consumer Products", "Market Trends"],
            }
    
    def set_graph_id(self, graph_id: str):
        """Set graph ID for Zep search"""
        self.graph_id = graph_id
    
    def generate_profiles_from_entities(
        self,
        entities: List[EntityNode],
        use_llm: bool = True,
        progress_callback: Optional[callable] = None,
        graph_id: Optional[str] = None,
        parallel_count: int = 5,
        realtime_output_path: Optional[str] = None,
        output_platform: str = "reddit"
    ) -> List[OasisAgentProfile]:
        """
        Batch generate Agent Profiles from entities (supports parallel generation)

        Args:
            entities: List of entities
            use_llm: Whether to use LLM for detailed persona generation
            progress_callback: Progress callback function (current, total, message)
            graph_id: Graph ID for Zep search to get richer context
            parallel_count: Number of parallel generations, default 5
            realtime_output_path: File path for real-time writing (writes after each generation)
            output_platform: Output platform format ("reddit" or "twitter")

        Returns:
            List of Agent Profiles
        """
        import concurrent.futures
        from threading import Lock
        
        # Set graph_id for Zep search
        if graph_id:
            self.graph_id = graph_id
        
        total = len(entities)
        profiles = [None] * total  # Pre-allocate list to maintain order
        completed_count = [0]  # Use list for closure modification
        lock = Lock()
        
        # Helper function for real-time file writing
        def save_profiles_realtime():
            """Save generated profiles to file in real-time"""
            if not realtime_output_path:
                return
            
            with lock:
                # Filter to already-generated profiles
                existing_profiles = [p for p in profiles if p is not None]
                if not existing_profiles:
                    return
                
                try:
                    if output_platform == "reddit":
                        # Reddit JSON format
                        profiles_data = [p.to_reddit_format() for p in existing_profiles]
                        with open(realtime_output_path, 'w', encoding='utf-8') as f:
                            json.dump(profiles_data, f, ensure_ascii=False, indent=2)
                    else:
                        # Twitter CSV format
                        import csv
                        profiles_data = [p.to_twitter_format() for p in existing_profiles]
                        if profiles_data:
                            fieldnames = list(profiles_data[0].keys())
                            with open(realtime_output_path, 'w', encoding='utf-8', newline='') as f:
                                writer = csv.DictWriter(f, fieldnames=fieldnames)
                                writer.writeheader()
                                writer.writerows(profiles_data)
                except Exception as e:
                    logger.warning(f"Real-time profile save failed: {e}")
        
        def generate_single_profile(idx: int, entity: EntityNode) -> tuple:
            """Worker function to generate a single profile"""
            entity_type = entity.get_entity_type() or "Entity"
            
            try:
                profile = self.generate_profile_from_entity(
                    entity=entity,
                    user_id=idx,
                    use_llm=use_llm
                )
                
                # Output generated persona to console and log in real-time
                self._print_generated_profile(entity.name, entity_type, profile)
                
                return idx, profile, None
                
            except Exception as e:
                logger.error(f"Failed to generate persona for entity {entity.name}: {str(e)}")
                # Create a basic fallback profile
                fallback_profile = OasisAgentProfile(
                    user_id=idx,
                    user_name=self._generate_username(entity.name),
                    name=entity.name,
                    bio=f"{entity_type}: {entity.name}",
                    persona=entity.summary or f"A participant in market discussions.",
                    source_entity_uuid=entity.uuid,
                    source_entity_type=entity_type,
                )
                return idx, fallback_profile, str(e)
        
        # Clamp: the value comes from the API request and sizes a thread pool
        try:
            parallel_count = int(parallel_count)
        except (TypeError, ValueError):
            parallel_count = 5
        parallel_count = max(1, min(parallel_count, self.MAX_PARALLEL_PROFILES))

        logger.info(f"Starting parallel generation of {total} Agent personas (parallel: {parallel_count})...")
        print(f"\n{'='*60}")
        print(f"Generating Agent Personas - {total} entities, parallel: {parallel_count}")
        print(f"{'='*60}\n")
        
        # Use thread pool for parallel execution
        with concurrent.futures.ThreadPoolExecutor(max_workers=parallel_count) as executor:
            # Submit all tasks
            future_to_entity = {
                executor.submit(generate_single_profile, idx, entity): (idx, entity)
                for idx, entity in enumerate(entities)
            }
            
            # Collect results
            for future in concurrent.futures.as_completed(future_to_entity):
                idx, entity = future_to_entity[future]
                entity_type = entity.get_entity_type() or "Entity"
                
                try:
                    result_idx, profile, error = future.result()
                    profiles[result_idx] = profile
                    
                    with lock:
                        completed_count[0] += 1
                        current = completed_count[0]
                    
                    # Write to file in real-time
                    save_profiles_realtime()
                    
                    if progress_callback:
                        progress_callback(
                            current, 
                            total, 
                            f"Completed {current}/{total}: {entity.name} ({entity_type})"
                        )
                    
                    if error:
                        logger.warning(f"[{current}/{total}] {entity.name} using fallback persona: {error}")
                    else:
                        logger.info(f"[{current}/{total}] Successfully generated persona: {entity.name} ({entity_type})")
                        
                except Exception as e:
                    logger.error(f"Exception processing entity {entity.name}: {str(e)}")
                    with lock:
                        completed_count[0] += 1
                    profiles[idx] = OasisAgentProfile(
                        user_id=idx,
                        user_name=self._generate_username(entity.name),
                        name=entity.name,
                        bio=f"{entity_type}: {entity.name}",
                        persona=entity.summary or "A participant in market discussions.",
                        source_entity_uuid=entity.uuid,
                        source_entity_type=entity_type,
                    )
                    # Write to file in real-time (even for fallback profiles)
                    save_profiles_realtime()
        
        print(f"\n{'='*60}")
        print(f"Persona generation complete! Generated {len([p for p in profiles if p])} Agents")
        print(f"{'='*60}\n")
        
        return profiles
    
    def _print_generated_profile(self, entity_name: str, entity_type: str, profile: OasisAgentProfile):
        """Output generated persona to console in real-time (full content, not truncated)"""
        separator = "-" * 70
        
        # Build complete output content (not truncated)
        topics_str = ', '.join(profile.interested_topics) if profile.interested_topics else 'None'

        output_lines = [
            f"\n{separator}",
            f"[Generated] {entity_name} ({entity_type})",
            f"{separator}",
            f"Username: {profile.user_name}",
            f"",
            f"[Bio]",
            f"{profile.bio}",
            f"",
            f"[Detailed Persona]",
            f"{profile.persona}",
            f"",
            f"[Basic Attributes]",
            f"Age: {profile.age} | Gender: {profile.gender} | MBTI: {profile.mbti}",
            f"Profession: {profile.profession} | Country: {profile.country}",
            f"Interest Topics: {topics_str}",
            separator
        ]

        output = "\n".join(output_lines)

        # Output to console only (avoid duplication, logger no longer outputs full content)
        print(output)
    
    def save_profiles(
        self,
        profiles: List[OasisAgentProfile],
        file_path: str,
        platform: str = "reddit"
    ):
        """
        Save Profile to file (choose correct format based on platform)

        OASIS platform format requirements:
        - Twitter: CSV format
        - Reddit: JSON format

        Args:
            profiles: List of profiles
            file_path: File path
            platform: Platform type ("reddit" or "twitter")
        """
        if platform == "twitter":
            self._save_twitter_csv(profiles, file_path)
        else:
            self._save_reddit_json(profiles, file_path)
    
    def _save_twitter_csv(self, profiles: List[OasisAgentProfile], file_path: str):
        """
        Save Twitter Profile as CSV format (OASIS official format)

        OASIS Twitter required CSV fields:
        - user_id: User ID (sequential from 0 based on CSV order)
        - name: User's real name
        - username: System username
        - user_char: Detailed persona description (injected into LLM system prompt, guides Agent behavior)
        - description: Short public bio (displayed on user profile page)

        user_char vs description:
        - user_char: Internal use, LLM system prompt, determines how Agent thinks and acts
        - description: External display, visible to other users
        """
        import csv
        
        # Ensure file extension is .csv
        if not file_path.endswith('.csv'):
            file_path = file_path.replace('.json', '.csv')
        
        with open(file_path, 'w', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            
            # Write OASIS required headers
            headers = ['user_id', 'name', 'username', 'user_char', 'description']
            writer.writerow(headers)
            
            # Write data rows
            for idx, profile in enumerate(profiles):
                # user_char: Full persona (bio + persona), for LLM system prompt
                user_char = profile.bio
                if profile.persona and profile.persona != profile.bio:
                    user_char = f"{profile.bio} {profile.persona}"
                # Replace newlines with spaces for CSV
                user_char = user_char.replace('\n', ' ').replace('\r', ' ')
                
                # description: Short bio, for external display
                description = profile.bio.replace('\n', ' ').replace('\r', ' ')
                
                row = [
                    idx,                    # user_id: Sequential ID from 0
                    profile.name,           # name: Real name
                    profile.user_name,      # username: Username
                    user_char,              # user_char: Full persona (internal LLM use)
                    description             # description: Short bio (external display)
                ]
                writer.writerow(row)
        
        logger.info(f"Saved {len(profiles)} Twitter Profiles to {file_path} (OASIS CSV format)")
    
    def _normalize_gender(self, gender: Optional[str]) -> str:
        """
        Normalize gender field to OASIS required English format

        OASIS requires: male, female, other
        """
        if not gender:
            return "other"
        
        gender_lower = gender.lower().strip()
        
        # Chinese/English mapping
        gender_map = {
            "男": "male",
            "女": "female",
            "机构": "other",
            "其他": "other",
            # English already valid
            "male": "male",
            "female": "female",
            "other": "other",
        }
        
        return gender_map.get(gender_lower, "other")
    
    def _save_reddit_json(self, profiles: List[OasisAgentProfile], file_path: str):
        """
        Save Reddit Profile as JSON format

        Uses format consistent with to_reddit_format() to ensure OASIS can read correctly.
        Must include user_id field - this is key for OASIS agent_graph.get_agent() matching!

        Required fields:
        - user_id: User ID (integer, for matching poster_agent_id in initial_posts)
        - username: Username
        - name: Display name
        - bio: Short bio
        - persona: Detailed persona
        - age: Age (integer)
        - gender: "male", "female", or "other"
        - mbti: MBTI type
        - country: Country
        """
        data = []
        for idx, profile in enumerate(profiles):
            # Use format consistent with to_reddit_format()
            item = {
                "user_id": profile.user_id if profile.user_id is not None else idx,  # Critical: must include user_id
                "username": profile.user_name,
                "name": profile.name,
                "bio": profile.bio[:150] if profile.bio else f"{profile.name}",
                "persona": profile.persona or f"{profile.name} is a participant in social discussions.",
                "karma": profile.karma if profile.karma else 1000,
                "created_at": profile.created_at,
                # OASIS required fields - ensure all have default values
                "age": profile.age if profile.age else 30,
                "gender": self._normalize_gender(profile.gender),
                "mbti": profile.mbti if profile.mbti else "ISTJ",
                "country": profile.country if profile.country else "United States",
            }
            
            # Optional fields
            if profile.profession:
                item["profession"] = profile.profession
            if profile.interested_topics:
                item["interested_topics"] = profile.interested_topics
            
            data.append(item)
        
        with open(file_path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        
        logger.info(f"Saved {len(profiles)} Reddit Profiles to {file_path} (JSON format, includes user_id field)")

    # Keep old method name as alias for backward compatibility
    def save_profiles_to_json(
        self,
        profiles: List[OasisAgentProfile],
        file_path: str,
        platform: str = "reddit"
    ):
        """[Deprecated] Please use save_profiles() method"""
        logger.warning("save_profiles_to_json is deprecated, please use save_profiles method")
        self.save_profiles(profiles, file_path, platform)

