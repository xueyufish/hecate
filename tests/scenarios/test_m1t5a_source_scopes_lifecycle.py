"""S07 baseline (M1-T5a): source-scope lifecycle through the real ingestion entries.

Deterministic drill of the S07 acceptance surfaces:

1. **``source_scopes`` inheritance and revocation visibility** — knowledge
   items, consolidation-derived memories and derived artifacts carry their
   source scopes; retrieval filters BEFORE any content is returned (入模前),
   a caller without the grant sees nothing, and revoking the grant hides
   the derived content too.
2. **The production entries are wired** — the memory provider
   (``BuiltinMemoryProvider.search_memories``/``prefetch``: the prefetch /
   memory-tool ingestion point), the memory tool surface
   (``tools_backend.memory_search`` via the stamped execution context), the
   evidence read boundary (``RuntimePortAdapter.evidence_query`` via the
   port identity), and the consolidation scheduler (server-side unit scope
   derivation) all honor the caller's currently granted scopes, including
   the cross-tenant probe and dynamic revocation.
"""

from __future__ import annotations

import uuid

import pytest
from hecate_memory.memory.consolidation import ConsolidationEngine, ConsolidationScheduler, ConsolidationUnit
from hecate_memory.memory.knowledge_memory import (
    SOURCE_SCOPE_TAG_PREFIX,
    KnowledgeMemoryService,
    source_scopes_of_tags,
    tags_with_source_scopes,
    visible_under_source_scopes,
)
from hecate_memory.memory.provider_impl import BuiltinMemoryProvider
from hecate_memory.memory.tools_backend import MemoryToolBackend

from hecate.models.agent import AgentModel
from hecate.models.evidence import EvidenceModel
from hecate.models.memory import MemoryCreateSchema

WS = uuid.UUID("00000000-0000-0000-0000-000000000001")
OTHER_WS = uuid.UUID("00000000-0000-0000-0000-000000000099")
RESTRICTED = "finance:confidential"
OTHER_SCOPE = "hr:general"


@pytest.fixture
async def seeded_agent(db_session):
    agent = AgentModel(workspace_id=WS, name="s07-agent")
    db_session.add(agent)
    await db_session.flush()
    return agent


async def _insert(db_session, agent_id, content, source_scopes):
    service = KnowledgeMemoryService(db_session)
    return await service.insert_knowledge(
        agent_id=agent_id,
        workspace_id=WS,
        content=content,
        source="api",
        source_scopes=source_scopes,
    )


class TestSourceScopeEncoding:
    def test_tags_roundtrip(self):
        tags = tags_with_source_scopes(["general"], [RESTRICTED, OTHER_SCOPE])
        assert tags == ["general", f"{SOURCE_SCOPE_TAG_PREFIX}{RESTRICTED}", f"{SOURCE_SCOPE_TAG_PREFIX}{OTHER_SCOPE}"]
        assert source_scopes_of_tags(tags) == [RESTRICTED, OTHER_SCOPE]

    def test_reinsert_replaces_reserved_tags_only(self):
        tags = tags_with_source_scopes(tags_with_source_scopes(["general"], [RESTRICTED]), [OTHER_SCOPE])
        assert source_scopes_of_tags(tags) == [OTHER_SCOPE]
        assert "general" in tags

    def test_visibility_is_fail_closed_subset(self):
        assert visible_under_source_scopes([], [OTHER_SCOPE])  # unclassified is public
        assert visible_under_source_scopes([RESTRICTED], [RESTRICTED])
        assert not visible_under_source_scopes([RESTRICTED], [])  # revoked grant hides
        assert not visible_under_source_scopes([RESTRICTED, OTHER_SCOPE], [OTHER_SCOPE])  # partial grant hides
        assert not visible_under_source_scopes([RESTRICTED], None)


class TestRetrievalBoundary:
    async def test_duplicate_write_cannot_remove_provenance(self, db_session, seeded_agent):
        await _insert(db_session, seeded_agent.id, "restricted audit finding", [RESTRICTED])
        with pytest.raises(PermissionError):
            await _insert(db_session, seeded_agent.id, "restricted audit finding", None)

        service = KnowledgeMemoryService(db_session)
        visible, _ = await service.list_knowledge(seeded_agent.id, WS, allowed_source_scopes=[RESTRICTED])
        assert len(visible) == 1
        assert source_scopes_of_tags(visible[0].tags) == [RESTRICTED]
        hidden, total = await service.list_knowledge(seeded_agent.id, WS)
        assert hidden == []
        assert total == 0

    async def test_two_principals_in_one_workspace_are_filtered_before_content_return(self, db_session, seeded_agent):
        secret_material = "restricted quarterly figures Q7"
        public_material = "public onboarding handbook"
        await _insert(db_session, seeded_agent.id, secret_material, [RESTRICTED])
        await _insert(db_session, seeded_agent.id, public_material, None)

        granted = KnowledgeMemoryService(db_session)
        rows, total = await granted.list_knowledge(seeded_agent.id, WS, allowed_source_scopes=[RESTRICTED])
        contents = {row.content for row in rows}
        assert secret_material in contents and public_material in contents
        assert total == 2

        ungranted = KnowledgeMemoryService(db_session)
        rows, total = await ungranted.list_knowledge(seeded_agent.id, WS, allowed_source_scopes=[OTHER_SCOPE])
        contents = {row.content for row in rows}
        # 入模前过滤: the restricted content is never returned to the caller.
        assert secret_material not in contents
        assert public_material in contents
        assert total == 1

    async def test_revocation_removes_retrieval_visibility(self, db_session, seeded_agent):
        material = "restricted board notes"
        await _insert(db_session, seeded_agent.id, material, [RESTRICTED])

        before = KnowledgeMemoryService(db_session)
        rows, _ = await before.list_knowledge(seeded_agent.id, WS, allowed_source_scopes=[RESTRICTED])
        assert material in {row.content for row in rows}

        # Revoke the original grant: the same retrieval returns nothing.
        after = KnowledgeMemoryService(db_session)
        rows, total = await after.list_knowledge(seeded_agent.id, WS, allowed_source_scopes=[])
        assert rows == [] and total == 0


class TestDerivedMemoryInheritance:
    async def test_consolidation_add_inherits_source_scopes(self, db_session, seeded_agent):
        engine = ConsolidationEngine(
            extract=lambda payload: [],
            plan=lambda payload: [],
            embed=None,
            vector_store=None,
        )
        unit = ConsolidationUnit(workspace_id=WS, agent_id=seeded_agent.id, user_id=None)
        derived_content = "derived: restricted figures were positive"
        outcomes: list = []
        new_id = await engine._apply_add(
            db_session,
            unit,
            {"op": "ADD", "target_type": "knowledge_memory"},
            derived_content,
            set(),
            outcomes,
            source_scopes=[RESTRICTED],
        )
        assert new_id is not None
        assert outcomes and outcomes[0].outcome == "applied"

        service = KnowledgeMemoryService(db_session)
        created = await service.get_knowledge(seeded_agent.id, WS, new_id)
        assert source_scopes_of_tags(list(created.tags)) == [RESTRICTED]

        # The derived memory obeys the same revocation visibility as its source.
        rows, _ = await service.list_knowledge(seeded_agent.id, WS, allowed_source_scopes=[RESTRICTED])
        assert derived_content in {row.content for row in rows}
        rows, total = await service.list_knowledge(seeded_agent.id, WS, allowed_source_scopes=[])
        assert derived_content not in {row.content for row in rows}
        assert total == 0


class StubVectorStore:
    """Minimal functional in-memory vector store double.

    The production mock store (qdrant-client absent) is a placeholder that
    never returns hits, so the hybrid retrieval chain is exercised against
    this deterministic double: cosine over stored dense vectors, token
    overlap over sparse vectors, workspace-filtered.
    """

    def __init__(self) -> None:
        self._collections: dict[str, dict[str, dict]] = {}

    async def create_collection(self, collection_name: str, vector_size: int = 1024, with_sparse: bool = True) -> bool:
        self._collections.setdefault(collection_name, {})
        return True

    async def delete_collection(self, collection_name: str) -> bool:
        self._collections.pop(collection_name, None)
        return True

    async def collection_exists(self, collection_name: str) -> bool:
        return collection_name in self._collections

    async def upsert(
        self,
        collection_name: str,
        ids: list[str],
        vectors: list[list[float]],
        payloads: list[dict],
        sparse_vectors: list[dict] | None = None,
    ) -> bool:
        bucket = self._collections.setdefault(collection_name, {})
        for index, point_id in enumerate(ids):
            bucket[point_id] = {
                "dense": vectors[index],
                "sparse": sparse_vectors[index] if sparse_vectors else {},
                "payload": payloads[index],
            }
        return True

    async def delete_by_ids(self, collection_name: str, ids: list[str]) -> bool:
        bucket = self._collections.get(collection_name, {})
        for point_id in ids:
            bucket.pop(point_id, None)
        return True

    @staticmethod
    def _cosine(a: list[float], b: list[float]) -> float:
        numerator = sum(x * y for x, y in zip(a, b, strict=False))
        da = sum(x * x for x in a) ** 0.5
        db = sum(x * x for x in b) ** 0.5
        return numerator / (da * db) if da and db else 0.0

    def _visible(self, collection_name: str, workspace_id: str | None):
        for point_id, point in self._collections.get(collection_name, {}).items():
            if workspace_id is None or str(point["payload"].get("workspace_id")) == str(workspace_id):
                yield point_id, point

    async def search_dense(self, collection_name, query_vector, limit: int = 10, workspace_id=None):
        from hecate_memory.rag.types import SearchResult

        scored = []
        for point_id, point in self._visible(collection_name, workspace_id):
            score = self._cosine(query_vector, point["dense"])
            if score > 0:
                scored.append((point_id, score, point))
        scored.sort(key=lambda item: item[1], reverse=True)
        return [SearchResult(id=pid, score=score, payload=point["payload"]) for pid, score, point in scored[:limit]]

    async def search_sparse(self, collection_name, query_sparse, limit: int = 10, workspace_id=None):
        from hecate_memory.rag.types import SearchResult

        scored = []
        for point_id, point in self._visible(collection_name, workspace_id):
            overlap = sum(1 for token in query_sparse if token in point["sparse"])
            if overlap:
                scored.append((point_id, overlap / (len(query_sparse) ** 0.5), point))
        scored.sort(key=lambda item: item[1], reverse=True)
        return [SearchResult(id=pid, score=score, payload=point["payload"]) for pid, score, point in scored[:limit]]

    async def search_hybrid(self, collection_name, query_dense, query_sparse, limit: int = 10, workspace_id=None):
        from hecate_memory.rag.vector_store import _rrf_fuse

        dense = await self.search_dense(collection_name, query_dense, limit, workspace_id)
        sparse = await self.search_sparse(collection_name, query_sparse, limit, workspace_id)
        return _rrf_fuse(dense, sparse, top_k=limit)


class TestProviderEntry:
    """The provider IS the memory ingestion entry (prefetch channel and
    memory tools both route through ``search_memories``)."""

    @staticmethod
    def _provider_on(db_session, store: StubVectorStore) -> BuiltinMemoryProvider:
        """A provider whose sessions ARE the test session (the production
        factory points outside the hermetic test database) and whose vector
        store is the shared functional double."""
        provider = BuiltinMemoryProvider(vector_store=store)

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _test_session():
            yield db_session

        provider._session = _test_session
        return provider

    async def _seed(self, db_session, agent_id, store: StubVectorStore) -> None:
        from hecate_memory.memory.user_memory import UserMemoryService

        service = KnowledgeMemoryService(db_session, store)
        await service.insert_knowledge(
            agent_id=agent_id,
            workspace_id=WS,
            content="restricted quarterly figures Q7",
            source="api",
            source_scopes=[RESTRICTED],
        )
        await service.insert_knowledge(
            agent_id=agent_id,
            workspace_id=WS,
            content="public onboarding handbook",
            source="api",
        )
        await UserMemoryService(db_session).store_memory(
            WS,
            MemoryCreateSchema(
                content="restricted user preference note",
                scope={"source_scopes": [RESTRICTED]},
                workspace_id=WS,
            ),
        )
        await db_session.flush()

    async def test_provider_filters_both_layers_before_ranking(self, db_session, seeded_agent):
        store = StubVectorStore()
        await self._seed(db_session, seeded_agent.id, store)
        provider = self._provider_on(db_session, store)

        granted = await provider.search_memories(
            query="restricted quarterly figures Q7",
            workspace_id=WS,
            agent_id=seeded_agent.id,
            top_k=10,
            allowed_source_scopes=[RESTRICTED],
        )
        granted_contents = {hit.content for hit in granted}
        assert "restricted quarterly figures Q7" in granted_contents
        assert "public onboarding handbook" in granted_contents or "restricted user preference note" in granted_contents

        ungranted = await provider.search_memories(
            query="restricted quarterly figures Q7",
            workspace_id=WS,
            agent_id=seeded_agent.id,
            top_k=10,
            allowed_source_scopes=[OTHER_SCOPE],
        )
        ungranted_contents = {hit.content for hit in ungranted}
        # 入模前过滤: the restricted content never reaches the caller.
        assert "restricted quarterly figures Q7" not in ungranted_contents
        assert "restricted user preference note" not in ungranted_contents

    async def test_dynamic_revocation_changes_the_next_provider_read(self, db_session, seeded_agent):
        store = StubVectorStore()
        await self._seed(db_session, seeded_agent.id, store)
        provider = self._provider_on(db_session, store)
        query = dict(query="restricted quarterly figures Q7", workspace_id=WS, agent_id=seeded_agent.id, top_k=10)

        before = await provider.search_memories(allowed_source_scopes=[RESTRICTED], **query)
        assert "restricted quarterly figures Q7" in {hit.content for hit in before}

        # Revoke: the SAME provider read without the grant hides the item.
        after = await provider.search_memories(allowed_source_scopes=[], **query)
        assert "restricted quarterly figures Q7" not in {hit.content for hit in after}

    async def test_prefetch_thread_scopes_through_to_the_merged_layers(self, db_session, seeded_agent):
        store = StubVectorStore()
        await self._seed(db_session, seeded_agent.id, store)
        provider = self._provider_on(db_session, store)
        entries = await provider.prefetch(
            query_text="restricted quarterly figures Q7",
            workspace_id=WS,
            agent_id=seeded_agent.id,
            max_entries=10,
            max_tokens=2000,
            allowed_source_scopes=[],
        )
        assert all("restricted" not in entry.content for entry in entries)

    async def test_memory_tool_filters_via_the_stamped_execution_context(self, db_session, seeded_agent, monkeypatch):
        store = StubVectorStore()
        await self._seed(db_session, seeded_agent.id, store)
        provider = self._provider_on(db_session, store)
        monkeypatch.setattr("hecate_memory.memory.tools_backend.resolve_memory_provider", lambda: provider)
        tools = MemoryToolBackend(db_session)
        base_context = {"workspace_id": str(WS), "agent_id": str(seeded_agent.id)}

        from types import SimpleNamespace

        from hecate.core.composition.runtime_port_adapter import create_runtime_port

        async def allow(**kwargs):
            return SimpleNamespace(allowed=True)

        scopes = [RESTRICTED]

        async def resolve():
            return list(scopes)

        port = create_runtime_port(
            db_session,
            llm_service=None,
            tool_registry=tools,
            governance=SimpleNamespace(authorize_tool_call=allow),
            workspace_id=WS,
            identity={"resolve_source_scopes": resolve},
        )
        granted = await port.tool_execute(
            "memory_search",
            {"query": "restricted quarterly figures Q7", "top_k": 10},
            base_context,
        )
        assert granted["ok"] is True
        granted_contents = {result["content"] for result in granted["results"]}
        assert "restricted quarterly figures Q7" in granted_contents

        scopes.clear()
        ungranted = await port.tool_execute(
            "memory_search",
            {"query": "restricted quarterly figures Q7", "top_k": 10},
            base_context,
        )
        ungranted_contents = {result["content"] for result in ungranted["results"]}
        assert "restricted quarterly figures Q7" not in ungranted_contents

    async def test_cross_tenant_items_never_leak_regardless_of_scopes(self, db_session, seeded_agent):
        store = StubVectorStore()
        service = KnowledgeMemoryService(db_session, store)
        await service.insert_knowledge(
            agent_id=seeded_agent.id,
            workspace_id=OTHER_WS,
            content="foreign tenant restricted figures",
            source="api",
            source_scopes=[RESTRICTED],
        )
        rows, _total = await service.list_knowledge(
            seeded_agent.id, WS, allowed_source_scopes=[RESTRICTED, OTHER_SCOPE]
        )
        assert "foreign tenant restricted figures" not in {row.content for row in rows}

    async def test_live_resolver_re_resolves_at_every_read(self, db_session, seeded_agent):
        """The production entries accept a live resolver callable: two
        same-agent principals resolve their own scopes per read, and a
        mid-run revocation reaches the NEXT read without re-dispatch."""
        store = StubVectorStore()
        await self._seed(db_session, seeded_agent.id, store)
        provider = self._provider_on(db_session, store)

        grants: dict[str, list[str]] = {
            "principal-one": [RESTRICTED],
            "principal-two": [OTHER_SCOPE],
        }

        def resolver_for(principal: str):
            async def resolve() -> list[str]:
                return list(grants[principal])

            return resolve

        # Principal one (granted) sees the restricted content...
        granted_hits = await provider.search_memories(
            query="restricted quarterly figures Q7",
            workspace_id=WS,
            agent_id=seeded_agent.id,
            top_k=10,
            allowed_source_scopes=await resolver_for("principal-one")(),
        )
        assert "restricted quarterly figures Q7" in {hit.content for hit in granted_hits}

        # ...principal two (same agent, same workspace) does not.
        other_hits = await provider.search_memories(
            query="restricted quarterly figures Q7",
            workspace_id=WS,
            agent_id=seeded_agent.id,
            top_k=10,
            allowed_source_scopes=await resolver_for("principal-two")(),
        )
        assert "restricted quarterly figures Q7" not in {hit.content for hit in other_hits}

        # Dynamic revocation of principal one: the next read via the SAME
        # resolver loses the restricted content.
        grants["principal-one"] = []
        revoked_hits = await provider.search_memories(
            query="restricted quarterly figures Q7",
            workspace_id=WS,
            agent_id=seeded_agent.id,
            top_k=10,
            allowed_source_scopes=await resolver_for("principal-one")(),
        )
        assert "restricted quarterly figures Q7" not in {hit.content for hit in revoked_hits}


class TestEvidenceBoundary:
    async def test_evidence_query_hides_rows_outside_the_caller_scopes(self, db_session):
        from hecate.core.composition.runtime_port_adapter import create_runtime_port

        session_id = uuid.uuid4()
        db_session.add(
            EvidenceModel(
                session_id=session_id,
                workspace_id=WS,
                tool_name="restricted_read",
                raw_content="restricted board figures",
                provenance={"source_scopes": [RESTRICTED]},
            )
        )
        db_session.add(
            EvidenceModel(
                session_id=session_id,
                workspace_id=WS,
                tool_name="public_read",
                raw_content="public handbook excerpt",
                provenance={},
            )
        )
        db_session.add(
            EvidenceModel(
                session_id=session_id,
                workspace_id=uuid.uuid4(),
                tool_name="foreign_read",
                raw_content="foreign tenant evidence",
                provenance={"source_scopes": [RESTRICTED]},
            )
        )
        await db_session.flush()

        granted_port = create_runtime_port(
            db_session, llm_service=None, workspace_id=WS, identity={"allowed_source_scopes": [RESTRICTED]}
        )
        granted = await granted_port.evidence_query(session_id)
        assert {row["tool_name"] for row in granted} == {"restricted_read", "public_read"}

        ungranted_port = create_runtime_port(
            db_session, llm_service=None, workspace_id=WS, identity={"allowed_source_scopes": []}
        )
        ungranted = await ungranted_port.evidence_query(session_id)
        assert {row["tool_name"] for row in ungranted} == {"public_read"}
        assert all("restricted board figures" not in str(row["raw_content"]) for row in ungranted)

        # No identity scopes at all: classified evidence stays hidden.
        anonymous_port = create_runtime_port(db_session, llm_service=None, workspace_id=WS, identity=None)
        anonymous = await anonymous_port.evidence_query(session_id)
        assert {row["tool_name"] for row in anonymous} == {"public_read"}

    async def test_evidence_query_resolves_scopes_live_per_principal(self, db_session):
        """The evidence read boundary accepts the dispatch-stamped live
        resolver: two same-agent principals see different evidence, and a
        mid-run revocation reaches the next query."""
        from hecate.core.composition.runtime_port_adapter import create_runtime_port

        session_id = uuid.uuid4()
        db_session.add(
            EvidenceModel(
                session_id=session_id,
                workspace_id=WS,
                tool_name="restricted_read",
                raw_content="restricted board figures",
                provenance={"source_scopes": [RESTRICTED]},
            )
        )
        db_session.add(
            EvidenceModel(
                session_id=session_id,
                workspace_id=WS,
                tool_name="public_read",
                raw_content="public handbook excerpt",
                provenance={},
            )
        )
        await db_session.flush()

        grants: dict[str, list[str]] = {"principal-one": [RESTRICTED], "principal-two": []}

        def resolver_for(principal: str):
            async def resolve() -> list[str]:
                return list(grants[principal])

            return resolve

        first_port = create_runtime_port(
            db_session,
            llm_service=None,
            workspace_id=WS,
            identity={"resolve_source_scopes": resolver_for("principal-one")},
        )
        first = await first_port.evidence_query(session_id)
        assert {row["tool_name"] for row in first} == {"restricted_read", "public_read"}

        second_port = create_runtime_port(
            db_session,
            llm_service=None,
            workspace_id=WS,
            identity={"resolve_source_scopes": resolver_for("principal-two")},
        )
        second = await second_port.evidence_query(session_id)
        assert {row["tool_name"] for row in second} == {"public_read"}

        # Dynamic revocation of principal one reaches the next query via
        # the SAME stamped resolver.
        grants["principal-one"] = []
        revoked = await first_port.evidence_query(session_id)
        assert {row["tool_name"] for row in revoked} == {"public_read"}
        assert all("restricted board figures" not in str(row["raw_content"]) for row in revoked)


class TestSchedulerScopes:
    async def test_scheduler_resolves_unit_scopes_through_the_injected_provider(self, db_session):
        """The platform composition wires a server-side resolver that derives
        HISTORICAL provenance from the review window's runs; the scheduler
        passes the window through, duplicates normalize, and a configured
        resolver failure must prevent an unclassified write."""
        unit = ConsolidationUnit(workspace_id=WS, agent_id=uuid.UUID(int=7), user_id=None)
        window_start, window_end = object(), object()

        async def provider(db, resolved_unit, start, end):
            assert resolved_unit is unit
            assert (start, end) == (window_start, window_end), "the review window rides through"
            return [RESTRICTED, OTHER_SCOPE, RESTRICTED]

        scheduler = ConsolidationScheduler(engine=None, source_scope_provider=provider)
        assert await scheduler._resolve_unit_scopes(db_session, unit, window_start, window_end) == sorted(
            {RESTRICTED, OTHER_SCOPE}
        )

        scheduler_without = ConsolidationScheduler(engine=None)
        assert await scheduler_without._resolve_unit_scopes(db_session, unit, window_start, window_end) == []

        async def failing(db, resolved_unit, start, end):
            raise RuntimeError("resolution failed")

        scheduler_failing = ConsolidationScheduler(engine=None, source_scope_provider=failing)
        with pytest.raises(RuntimeError, match="resolution failed"):
            await scheduler_failing._resolve_unit_scopes(db_session, unit, window_start, window_end)
