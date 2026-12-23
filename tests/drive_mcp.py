"""Gate 4: drive the engine the way HIVE does, over MCP stdio only. python tests/drive_mcp.py <video> [clips]
Set HIVE_VAULT_QUEUE to a scratch folder first. It never approves anything, so nothing can be scheduled."""
import asyncio
import json
import os
import sys
import time

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main(video, n):
    params = StdioServerParameters(command=sys.executable, args=["mcp_server/server.py"], env=dict(os.environ))
    async with stdio_client(params, errlog=open(os.devnull, "w")) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        print("tools:", [t.name for t in (await s.list_tools()).tools])

        async def call(name, **a):
            t = time.time()
            res = await s.call_tool(name, a)
            text = [c.text for c in res.content]
            print(f"{name}: {'ERROR ' if res.isError else ''}{time.time() - t:.0f}s", text[0][:160].replace("\n", " ") if res.isError else "")
            return res.isError, res.structuredContent or (None if res.isError else json.loads(text[0]))
        _, a = await call("ingest_vod", path=video)
        _, cuts = await call("generate_cuts", asset_id=a["asset_id"], count=n)
        ids = [c["clip_id"] for c in cuts["result"]]
        for c in cuts["result"]:
            print("  ", c["clip_id"], round(c["final_score"], 2), c["features"], c["platform_fit"], "|", c["title"])
        for i, cid in enumerate(ids):
            err, _ = await call("render_clip", clip_id=cid, lane="studio" if i == 0 else "fast")
            assert not err, "see the ERROR line above"
        err, note = await call("queue_review", clip_ids=ids)
        assert not err, "see the ERROR line above"
        err, _ = await call("schedule_post", note_path=note["result"])
        assert err, "an unapproved note must be refused"
        await call("query_analytics")
        print(json.dumps((await call("pipeline_status"))[1]))

asyncio.run(main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 3))
