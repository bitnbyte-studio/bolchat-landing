import uuid
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.dependencies import CurrentUserDep, DatabaseDep
from app.models.agent import Agent, AgentStatus
from app.schemas.agent import AgentCreate, AgentUpdate

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/agents", tags=["agents"])


def _serialize_agent(agent: Agent) -> dict[str, Any]:
    return {
        "id": str(agent.id),
        "name": agent.name,
        "description": agent.description,
        "system_prompt": agent.system_prompt,
        "status": agent.status,
        "settings": agent.settings,
        "organization_id": str(agent.organization_id),
        "created_at": agent.created_at.isoformat() if agent.created_at else None,
        "updated_at": agent.updated_at.isoformat() if agent.updated_at else None,
    }


@router.get("")
async def list_agents(
    user: CurrentUserDep,
    db: DatabaseDep
):
    """List all agents for the current organization."""
    result = await db.execute(
        select(Agent)
        .where(Agent.organization_id == user.organization_id)
        .order_by(Agent.created_at.desc())
    )
    agents = result.scalars().all()
    return {"success": True, "data": [_serialize_agent(a) for a in agents]}


@router.post("", status_code=201)
async def create_agent(
    body: AgentCreate,
    user: CurrentUserDep,
    db: DatabaseDep
):
    """Create a new agent for the organization (one per org rule)."""
    # 1. Enforce one agent per organization constraint
    existing_result = await db.execute(
        select(Agent).where(Agent.organization_id == user.organization_id)
    )
    if existing_result.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, 
            detail="Organization already has an active agent. Only one agent is allowed per organization."
        )

    agent = Agent(
        name=body.name,
        description=body.description,
        system_prompt=body.system_prompt,
        settings=body.settings,
        organization_id=user.organization_id,
        status=AgentStatus.DRAFT
    )
    db.add(agent)
    await db.commit()
    await db.refresh(agent)
    return {"success": True, "data": _serialize_agent(agent)}


@router.get("/{agent_id}")
async def get_agent(
    agent_id: uuid.UUID,
    user: CurrentUserDep,
    db: DatabaseDep
):
    """Get details of a specific agent."""
    result = await db.execute(
        select(Agent).where(Agent.id == agent_id, Agent.organization_id == user.organization_id)
    )
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    return {"success": True, "data": _serialize_agent(agent)}


@router.patch("/{agent_id}")
async def update_agent(
    agent_id: uuid.UUID,
    body: AgentUpdate,
    user: CurrentUserDep,
    db: DatabaseDep
):
    """Update a specific agent."""
    result = await db.execute(
        select(Agent).where(Agent.id == agent_id, Agent.organization_id == user.organization_id)
    )
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    update_data = body.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(agent, key, value)

    await db.commit()
    await db.refresh(agent)
    return {"success": True, "data": _serialize_agent(agent)}


@router.delete("/{agent_id}", status_code=204)
async def delete_agent(
    agent_id: uuid.UUID,
    user: CurrentUserDep,
    db: DatabaseDep
):
    """Delete a specific agent."""
    result = await db.execute(
        select(Agent).where(Agent.id == agent_id, Agent.organization_id == user.organization_id)
    )
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    await db.delete(agent)
    await db.commit()
    return None


@router.post("/{agent_id}/publish")
async def publish_agent(
    agent_id: uuid.UUID,
    user: CurrentUserDep,
    db: DatabaseDep
):
    """Mark an agent as published."""
    result = await db.execute(
        select(Agent).where(Agent.id == agent_id, Agent.organization_id == user.organization_id)
    )
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    agent.status = AgentStatus.PUBLISHED
    await db.commit()
    await db.refresh(agent)
    return {"success": True, "data": _serialize_agent(agent)}


class PreviewRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=5, ge=1, le=20)


@router.post("/{agent_id}/preview")
async def preview_agent_chat(
    agent_id: uuid.UUID,
    body: PreviewRequest,
    user: CurrentUserDep,
    db: DatabaseDep,
):
    """
    Dashboard-only preview endpoint.
    Uses JWT auth so the logged-in user can test their bot
    without needing an API key.
    """
    from app.dependencies import get_qdrant
    from app.services.rag import LLMProviderError, answer_query

    # Verify agent belongs to user's organization
    result = await db.execute(
        select(Agent).where(Agent.id == agent_id, Agent.organization_id == user.organization_id)
    )
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    qdrant = await get_qdrant()
    try:
        response, _ = await answer_query(
            qdrant=qdrant,
            organization_id=user.organization_id,
            agent_id=agent_id,
            question=body.question,
            top_k=body.top_k,
        )
        return {"success": True, "data": {"answer": response.answer, "sources": [s.model_dump() for s in response.sources]}}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except LLMProviderError as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The AI provider is temporarily unavailable. Please try again shortly.",
        ) from e


# ──────────────────────────────────────────────
# Knowledge Base Linking
# ──────────────────────────────────────────────

class LinkKBRequest(BaseModel):
    knowledge_base_id: uuid.UUID


@router.get("/{agent_id}/knowledge-bases")
async def list_agent_kbs(
    agent_id: uuid.UUID,
    user: CurrentUserDep,
    db: DatabaseDep,
):
    """List all knowledge bases linked to this agent."""
    from sqlalchemy.orm import selectinload
    result = await db.execute(
        select(Agent)
        .options(selectinload(Agent.knowledge_bases))
        .where(Agent.id == agent_id, Agent.organization_id == user.organization_id)
    )
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    return {"success": True, "data": [{"id": str(kb.id), "name": kb.name} for kb in agent.knowledge_bases]}


@router.post("/{agent_id}/knowledge-bases", status_code=201)
async def link_kb_to_agent(
    agent_id: uuid.UUID,
    body: LinkKBRequest,
    user: CurrentUserDep,
    db: DatabaseDep,
):
    """Link a knowledge base to this agent."""
    from app.models.agent import AgentKnowledgeBase
    from app.models.knowledge_base import KnowledgeBase

    # Verify agent
    result = await db.execute(
        select(Agent).where(Agent.id == agent_id, Agent.organization_id == user.organization_id)
    )
    if not result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Agent not found")

    # Verify KB belongs to same org
    result = await db.execute(
        select(KnowledgeBase).where(
            KnowledgeBase.id == body.knowledge_base_id,
            KnowledgeBase.organization_id == user.organization_id
        )
    )
    if not result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Knowledge base not found")

    # Check if already linked
    result = await db.execute(
        select(AgentKnowledgeBase).where(
            AgentKnowledgeBase.agent_id == agent_id,
            AgentKnowledgeBase.knowledge_base_id == body.knowledge_base_id
        )
    )
    if result.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Knowledge base already linked")

    link = AgentKnowledgeBase(agent_id=agent_id, knowledge_base_id=body.knowledge_base_id)
    db.add(link)
    await db.commit()
    return {"success": True, "message": "Knowledge base linked"}


@router.delete("/{agent_id}/knowledge-bases/{kb_id}", status_code=204)
async def unlink_kb_from_agent(
    agent_id: uuid.UUID,
    kb_id: uuid.UUID,
    user: CurrentUserDep,
    db: DatabaseDep,
):
    """Unlink a knowledge base from this agent."""
    from app.models.agent import AgentKnowledgeBase

    # Verify agent ownership
    result = await db.execute(
        select(Agent).where(Agent.id == agent_id, Agent.organization_id == user.organization_id)
    )
    if not result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Agent not found")

    result = await db.execute(
        select(AgentKnowledgeBase).where(
            AgentKnowledgeBase.agent_id == agent_id,
            AgentKnowledgeBase.knowledge_base_id == kb_id
        )
    )
    link = result.scalar_one_or_none()
    if not link:
        raise HTTPException(status_code=404, detail="Link not found")

    await db.delete(link)
    await db.commit()
    return None


# ──────────────────────────────────────────────
# Auto-Optimize
# ──────────────────────────────────────────────

@router.post("/{agent_id}/optimize")
async def optimize_agent(
    agent_id: uuid.UUID,
    user: CurrentUserDep,
    db: DatabaseDep,
):
    """
    Analyze recent conversations for this agent using an LLM and return
    actionable suggestions: knowledge gaps, system prompt improvements,
    and parameter recommendations.
    """
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import and_, desc
    from app.models.conversation import Conversation, Message, MessageRole
    from app.config import settings as app_settings

    # ── Verify agent ownership ──
    result = await db.execute(
        select(Agent).where(Agent.id == agent_id, Agent.organization_id == user.organization_id)
    )
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    # ── Fetch last 40 conversations for this agent (last 60 days) ──
    cutoff = datetime.now(timezone.utc) - timedelta(days=60)
    convs_result = await db.execute(
        select(Conversation)
        .where(
            and_(
                Conversation.organization_id == user.organization_id,
                Conversation.agent_id == agent_id,
                Conversation.created_at >= cutoff,
            )
        )
        .order_by(desc(Conversation.created_at))
        .limit(40)
    )
    conversations = convs_result.scalars().all()

    if not conversations:
        return {
            "success": True,
            "data": {
                "knowledge_gaps": [],
                "prompt_suggestions": [],
                "param_suggestions": {},
                "summary": "Not enough conversation data yet. Start getting users to chat with your agent, then run the optimizer again.",
                "conversations_analyzed": 0,
            },
        }

    # ── Build conversation transcripts for LLM ──
    conv_ids = [c.id for c in conversations]
    msgs_result = await db.execute(
        select(Message)
        .where(Message.conversation_id.in_(conv_ids))
        .order_by(Message.conversation_id, Message.created_at)
    )
    all_msgs = msgs_result.scalars().all()

    # Group by conversation
    conv_map: dict[uuid.UUID, list[Message]] = {}
    for msg in all_msgs:
        conv_map.setdefault(msg.conversation_id, []).append(msg)

    # Build compact transcripts (max 5 turns each, skip single-message convos)
    transcripts: list[str] = []
    short_answer_count = 0
    total_bot_msgs = 0
    for conv in conversations:
        msgs = conv_map.get(conv.id, [])
        if len(msgs) < 2:
            continue
        turns = []
        for m in msgs[-10:]:  # last 5 turns
            role = "User" if m.role == MessageRole.USER else "Bot"
            turns.append(f"{role}: {m.content[:300]}")
        transcripts.append("\n".join(turns))

        bot_msgs = [m for m in msgs if m.role == MessageRole.ASSISTANT]
        total_bot_msgs += len(bot_msgs)
        for bm in bot_msgs:
            txt = bm.content.lower()
            if any(p in txt for p in ["i don't know", "i'm not sure", "i cannot", "i don't have", "unable to", "don't have information", "reach out", "contact"]):
                short_answer_count += 1

    if not transcripts:
        return {
            "success": True,
            "data": {
                "knowledge_gaps": [],
                "prompt_suggestions": [],
                "param_suggestions": {},
                "summary": "Conversations found but no multi-turn exchanges to analyze yet.",
                "conversations_analyzed": len(conversations),
            },
        }

    # Trim to max 25 transcripts to keep prompt size reasonable
    sample = transcripts[:25]
    transcript_block = "\n\n---\n\n".join(
        f"[Conversation {i+1}]\n{t}" for i, t in enumerate(sample)
    )

    current_settings = agent.settings or {}
    current_prompt = agent.system_prompt or "(no system prompt set)"

    analysis_prompt = f"""You are an expert AI chatbot quality analyst. Analyze the following real customer conversations from a business chatbot and produce actionable improvement suggestions.

CURRENT AGENT SYSTEM PROMPT:
{current_prompt[:800]}

CURRENT AGENT SETTINGS:
- confidence_threshold: {current_settings.get('confidence_threshold', 85)}
- temperature: {current_settings.get('temperature', 0.4)}
- top_k: {current_settings.get('top_k', 5)}
- max_tokens: {current_settings.get('max_tokens', 1024)}

CONVERSATION TRANSCRIPTS ({len(sample)} sampled):
{transcript_block}

STATISTICS:
- Total conversations analyzed: {len(conversations)}
- Conversations with multi-turn exchanges: {len(transcripts)}
- Bot deflection/uncertainty rate: {round(short_answer_count / max(total_bot_msgs, 1) * 100)}%

Respond ONLY with valid JSON matching this exact schema, no markdown, no explanation:
{{
  "summary": "2-3 sentence plain-English summary of overall bot performance and key issues found",
  "knowledge_gaps": [
    {{
      "topic": "short topic name",
      "description": "what users were asking about that the bot couldn't answer",
      "frequency": "high|medium|low",
      "suggested_doc": "what document or content the owner should add to their knowledge base"
    }}
  ],
  "prompt_suggestions": [
    {{
      "title": "short improvement title",
      "reason": "why this change would improve the bot based on the conversations",
      "current_excerpt": "exact phrase from current prompt to replace, or empty string if adding new instruction",
      "suggested_text": "the exact new instruction text to add or replace with"
    }}
  ],
  "param_suggestions": {{
    "confidence_threshold": {{"value": <number 50-95>, "reason": "<why>"}},
    "temperature": {{"value": <number 0.1-0.9>, "reason": "<why>"}},
    "top_k": {{"value": <number 3-10>, "reason": "<why>"}}
  }}
}}

Rules:
- knowledge_gaps: list 1-5 real gaps found. Only include if you actually see users asking unanswered questions.
- prompt_suggestions: list 1-4 specific, actionable improvements. Do NOT suggest vague things like "be more helpful".
- param_suggestions: only suggest changes from current values if you have a specific reason from the data. Keep current value if fine.
- Be specific and grounded in the actual conversations above."""

    # ── Call LLM ──
    import json as json_lib
    raw_json: str | None = None

    try:
        if app_settings.primary_llm_provider == "gemini" or not app_settings.groq_api_key:
            from google import genai as google_genai
            client = google_genai.Client(api_key=app_settings.gemini_api_key)
            response = await client.aio.models.generate_content(
                model="gemini-2.0-flash",
                contents=analysis_prompt,
            )
            raw_json = response.text
        else:
            import groq as groq_lib
            groq_client = groq_lib.AsyncGroq(api_key=app_settings.groq_api_key)
            resp = await groq_client.chat.completions.create(
                model=app_settings.groq_model,
                messages=[{"role": "user", "content": analysis_prompt}],
                temperature=0.2,
                max_tokens=2000,
            )
            raw_json = resp.choices[0].message.content
    except Exception as e:
        logger.error("Optimizer LLM call failed: %s", e, exc_info=True)
        raise HTTPException(status_code=503, detail="AI analysis temporarily unavailable. Please try again.")

    # Strip markdown fences if present
    if raw_json:
        raw_json = raw_json.strip()
        if raw_json.startswith("```"):
            raw_json = raw_json.split("```")[1]
            if raw_json.startswith("json"):
                raw_json = raw_json[4:]
            raw_json = raw_json.strip()

    try:
        parsed = json_lib.loads(raw_json or "{}")
    except Exception:
        logger.error("Optimizer could not parse LLM JSON: %s", raw_json)
        raise HTTPException(status_code=502, detail="Could not parse analysis result. Please try again.")

    parsed["conversations_analyzed"] = len(conversations)
    return {"success": True, "data": parsed}

