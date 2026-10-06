"""The path of every console page and action (architecture §20.3, §20.4).

This is the frozen contract between the page modules: each links to the others' pages with these
names. An upper-case name is the route pattern, for the router. The lower-case function with the
same name gives the path of one page or action, for a link, a form or a redirect.

The paths of an item and of a proposal are below their campaign. Thus an action knows its
campaign page without a second read of the api.
"""

import uuid

Id = uuid.UUID | str

# --- Foundation (console/app.py) --------------------------------------------------------------

HOME = "/"
LOGIN = "/login"
LOGOUT = "/logout"
HEALTHZ = "/healthz"
STATIC = "/static"
STYLESHEET = STATIC + "/styles.css"

# --- Campaigns (pages/campaigns.py) -----------------------------------------------------------

# GET: the campaign list. POST: create a campaign from the new campaign form.
CAMPAIGNS = "/campaigns"
# GET: the new campaign form. Register it before `CAMPAIGN`, which has the same shape.
CAMPAIGN_NEW = "/campaigns/new"
# GET: one campaign with its items.
CAMPAIGN = "/campaigns/{campaign_id}"
# POST: regenerate `social`, `email`, `landing` or `poster`.
ASSET_REGENERATE = "/campaigns/{campaign_id}/assets/{asset}/regenerate"
# POST: the kill switch for the event of this campaign.
KILL_SWITCH = "/campaigns/{campaign_id}/cancel-pending"
# GET: one item with its complete content and the edit form.
ITEM = "/campaigns/{campaign_id}/items/{item_id}"
# POST: edit the content of an item.
ITEM_CONTENT = "/campaigns/{campaign_id}/items/{item_id}/content"
ITEM_APPROVE = "/campaigns/{campaign_id}/items/{item_id}/approve"
# POST: set or change the slot of an item.
ITEM_SCHEDULE = "/campaigns/{campaign_id}/items/{item_id}/schedule"
ITEM_PUBLISH_NOW = "/campaigns/{campaign_id}/items/{item_id}/publish-now"
ITEM_PAUSE = "/campaigns/{campaign_id}/items/{item_id}/pause"
ITEM_RESUME = "/campaigns/{campaign_id}/items/{item_id}/resume"
ITEM_CANCEL = "/campaigns/{campaign_id}/items/{item_id}/cancel"
# GET: the poster image with this hash, passed on from the api (architecture §19 item 58).
POSTER = "/posters/{sha256}"

# --- Connections (pages/connections.py) -------------------------------------------------------

# GET: the status of each connection, with the connect and disconnect forms.
CONNECTIONS = "/connections"
# POST: connect the email provider.
CONNECTION_EMAIL = "/connections/email"
# POST: start OAuth for `x` or `instagram`; the answer sends the browser to the platform.
CONNECTION_OAUTH_START = "/connections/{channel}/oauth/start"
CONNECTION_DISCONNECT = "/connections/{channel}/disconnect"

# --- Proposals (pages/proposals.py) -----------------------------------------------------------

# GET: the proposals of one campaign.
PROPOSALS = "/campaigns/{campaign_id}/proposals"
PROPOSAL_ACCEPT = "/campaigns/{campaign_id}/proposals/{proposal_id}/accept"
PROPOSAL_REJECT = "/campaigns/{campaign_id}/proposals/{proposal_id}/reject"

# --- Host stand-in (pages/standin.py) ---------------------------------------------------------

# GET: the event change form and the sales snapshot form of one campaign.
STANDIN = "/campaigns/{campaign_id}/host"
STANDIN_EVENT_CHANGE = "/campaigns/{campaign_id}/host/event-change"
STANDIN_SALES = "/campaigns/{campaign_id}/host/sales"


def campaign(campaign_id: Id) -> str:
    return CAMPAIGN.format(campaign_id=campaign_id)


def asset_regenerate(campaign_id: Id, asset: str) -> str:
    return ASSET_REGENERATE.format(campaign_id=campaign_id, asset=asset)


def kill_switch(campaign_id: Id) -> str:
    return KILL_SWITCH.format(campaign_id=campaign_id)


def item(campaign_id: Id, item_id: Id) -> str:
    return ITEM.format(campaign_id=campaign_id, item_id=item_id)


def item_content(campaign_id: Id, item_id: Id) -> str:
    return ITEM_CONTENT.format(campaign_id=campaign_id, item_id=item_id)


def item_approve(campaign_id: Id, item_id: Id) -> str:
    return ITEM_APPROVE.format(campaign_id=campaign_id, item_id=item_id)


def item_schedule(campaign_id: Id, item_id: Id) -> str:
    return ITEM_SCHEDULE.format(campaign_id=campaign_id, item_id=item_id)


def item_publish_now(campaign_id: Id, item_id: Id) -> str:
    return ITEM_PUBLISH_NOW.format(campaign_id=campaign_id, item_id=item_id)


def item_pause(campaign_id: Id, item_id: Id) -> str:
    return ITEM_PAUSE.format(campaign_id=campaign_id, item_id=item_id)


def item_resume(campaign_id: Id, item_id: Id) -> str:
    return ITEM_RESUME.format(campaign_id=campaign_id, item_id=item_id)


def item_cancel(campaign_id: Id, item_id: Id) -> str:
    return ITEM_CANCEL.format(campaign_id=campaign_id, item_id=item_id)


def poster(sha256: str) -> str:
    return POSTER.format(sha256=sha256)


def connection_oauth_start(channel: str) -> str:
    return CONNECTION_OAUTH_START.format(channel=channel)


def connection_disconnect(channel: str) -> str:
    return CONNECTION_DISCONNECT.format(channel=channel)


def proposals(campaign_id: Id) -> str:
    return PROPOSALS.format(campaign_id=campaign_id)


def proposal_accept(campaign_id: Id, proposal_id: Id) -> str:
    return PROPOSAL_ACCEPT.format(campaign_id=campaign_id, proposal_id=proposal_id)


def proposal_reject(campaign_id: Id, proposal_id: Id) -> str:
    return PROPOSAL_REJECT.format(campaign_id=campaign_id, proposal_id=proposal_id)


def standin(campaign_id: Id) -> str:
    return STANDIN.format(campaign_id=campaign_id)


def standin_event_change(campaign_id: Id) -> str:
    return STANDIN_EVENT_CHANGE.format(campaign_id=campaign_id)


def standin_sales(campaign_id: Id) -> str:
    return STANDIN_SALES.format(campaign_id=campaign_id)
