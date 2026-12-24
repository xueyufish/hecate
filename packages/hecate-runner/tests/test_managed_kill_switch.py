"""The managed channel observes the platform kill switch (M2-T4).

A ``403 kill-switch-frozen`` answer on the work-delivery routes is a
revocation observed through the channel surface: the host stops protected
actions (``authorization_revoked``) until a later successful pull clears it.
Evidence upload does not affect that state.
"""

from __future__ import annotations

import httpx


async def test_kill_switch_freeze_sets_revocation_until_a_successful_pull(tmp_path):
    from hecate_durable.storage import SqlDurableStore
    from hecate_runner.managed import ManagedChannel

    store = SqlDurableStore(f"sqlite:///{tmp_path / 'channel.db'}")
    store.create_schema()
    status = [403]

    async def respond(request):
        if status[0] == 0:
            raise httpx.ConnectError("platform offline", request=request)
        if status[0] == 403:
            return httpx.Response(
                403,
                json={
                    "detail": {"error": {"code": "kill-switch-frozen", "message": "kill_switch_workspace is active"}}
                },
            )
        return httpx.Response(status[0], json={})

    channel = ManagedChannel(
        base_url="http://platform.test",
        workspace_id="ws",
        trust_root="root",
        host_id="host",
        secret=b"secret",
        issuer_domain="issuer",
        store=store,
        transport=httpx.MockTransport(respond),
    )
    channel._credential = {"test": "verified-by-transport"}
    try:
        assert not channel.authorization_revoked
        pulled = await channel._request("GET", "/managed/host/pull", tolerate=(403,))
        assert pulled is None and channel.authorization_revoked
        # Evidence upload is ungated by the kill switch and leaves the revocation in place.
        status[0] = 200
        await channel._request("POST", "/managed/host/events")
        assert channel.authorization_revoked
        await channel._request("POST", "/managed/host/accept")
        assert channel.authorization_revoked
        # A successful work-delivery call after the release clears it.
        await channel._request("GET", "/managed/host/pull")
        assert not channel.authorization_revoked

        status[0] = 0
        assert await channel._request("GET", "/managed/host/pull?cursor=0") is None
        assert channel.authorization_revoked
        status[0] = 200
        await channel._request("POST", "/managed/host/events")
        assert channel.authorization_revoked
        await channel._request("GET", "/managed/host/pull?cursor=0")
        assert not channel.authorization_revoked
    finally:
        store.dispose()
