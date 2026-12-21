import asyncio

import httpx
import pytest
from conftest import RELATIONSHIP, oauth
from test_contract import operations, sample

from cloudprint_sdk import AsyncBearerClient, InvalidResponse


async def collect(iterator, asynchronous):
    if asynchronous:
        return [item async for item in iterator]
    return list(iterator)


async def test_all_paginated_resources_are_lazy_and_preserve_cursors(sdk, spec):
    routes = dict(operations(spec))
    calls = []

    def respond(request):
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json=oauth())
        calls.append(request.url.path)
        op = routes["GET", request.url.path]
        schema = op["responses"]["200"]["content"]["application/json"]["schema"]
        data = sample(spec, schema)
        cursor = request.url.params["cursor"]
        assert request.url.params["limit"] == "1"
        data["next_cursor"] = {"start": "a+/ =", "a+/ =": "end", "end": None}[cursor]
        if cursor == "a+/ =":
            for key in data.keys() - {"next_cursor"}:
                data[key] = []
        return httpx.Response(200, json=data)

    client = await sdk.account(respond)
    accounts = (await sdk.application(respond)).managed_accounts
    for resource in (
        client.agents,
        client.printers,
        client.print_jobs,
        accounts,
        accounts.invitations(RELATIONSHIP),
        accounts.agents(RELATIONSHIP),
    ):
        calls.clear()
        items = resource.iter_all(limit=1, cursor="start")
        assert not calls
        first = await anext(items) if sdk.asynchronous else next(items)
        assert len(calls) == 1
        assert await collect(items, sdk.asynchronous) == [first]
        assert len(calls) == 3 and len(set(calls)) == 1


async def test_iteration_stops_before_requesting_a_repeated_cursor(sdk):
    cursors = []

    def respond(request):
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json=oauth())
        cursors.append(request.url.params["cursor"])
        assert len(cursors) <= 2
        cursor = "second" if len(cursors) == 1 else "initial"
        return httpx.Response(200, json={"agents": [], "next_cursor": cursor})

    client = await sdk.account(respond)
    with pytest.raises(InvalidResponse):
        await collect(client.agents.iter_all(cursor="initial"), sdk.asynchronous)
    assert cursors == ["initial", "second"]


async def test_stopping_early_skips_the_next_page(sdk, spec):
    count = 0

    def respond(request):
        nonlocal count
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json=oauth())
        count += 1
        page = sample(spec, spec["components"]["schemas"]["PrinterList"])
        return httpx.Response(200, json=page)

    client = await sdk.account(respond)
    items = client.printers.iter_all()
    if sdk.asynchronous:
        await anext(items)
        await items.aclose()
    else:
        next(items)
        items.close()
    assert count == 1


async def test_cancelling_iteration_after_empty_page_stops_io():
    calls = []

    async def respond(request):
        calls.append(request.url.path)
        asyncio.current_task().cancel()
        return httpx.Response(200, json={"agents": [], "next_cursor": "more"})

    async with AsyncBearerClient(
        access_token="synthetic", transport=httpx.MockTransport(respond)
    ) as client:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.create_task(collect(client.agents.iter_all(), True))
    assert calls == ["/api/v1/agents"]


async def test_repeated_cursor_page_is_not_emitted_to_consumers(sdk, spec):
    def respond(request):
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json=oauth())
        page = sample(spec, spec["components"]["schemas"]["PrinterList"])
        page["next_cursor"] = "resume"
        return httpx.Response(200, json=page)

    client = await sdk.account(respond)
    pages = client.printers.iter_pages(cursor="resume")
    with pytest.raises(InvalidResponse):
        if sdk.asynchronous:
            await anext(pages)
        else:
            next(pages)
