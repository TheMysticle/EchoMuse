"""
Notification routes (em_notify): list what is waiting (any signed-in user),
add one or dismiss them (admin). Adding is how anything other than the Claude
bridge raises a notification, a Home Assistant automation calling the API
included; it pulses the named Echo's ring (or every Echo's, with no device)
until the user asks for it.
"""

from __future__ import annotations

from aiohttp import web

import em_auth as auth
import em_http
import em_notify


def register(app: web.Application) -> None:
    app.router.add_get("/api/notifications", _list)
    app.router.add_post("/api/notifications", _add)
    app.router.add_post("/api/notifications/dismiss", _dismiss)


@auth.require_auth
async def _list(request: web.Request) -> web.Response:
    device = request.query.get("device")
    items = em_notify.pending(device) if device else em_notify.all_items()
    return em_http.ok({"items": items})


@auth.require_admin
async def _add(request: web.Request) -> web.Response:
    body = await em_http.json_body(request)
    try:
        item = await em_notify.add({k: body.get(k) for k in ("title", "text", "device", "link")}, source="api")
    except ValueError as e:
        return em_http.error("invalid_notification", str(e), 400)
    return em_http.ok(item)


@auth.require_admin
async def _dismiss(request: web.Request) -> web.Response:
    body = await em_http.json_body(request)
    ids = body.get("ids")
    if ids == "all":
        ids = [i["id"] for i in em_notify.all_items()]
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        return em_http.error("invalid_ids", "ids is a list of notification ids, or \"all\"", 400)
    gone = await em_notify.dismiss(ids, by="the dashboard")
    return em_http.ok({"dismissed": [i["id"] for i in gone]})
