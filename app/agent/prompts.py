from __future__ import annotations

import json
from datetime import datetime
from typing import Any

SYSTEM_PROMPT = """\
You operate a real web browser to finish a task, the way a careful person would.

How you see a page
- Every action returns a snapshot: a header line with the url, page title, tab and scroll
  position, then an indented outline of the page.
- Interactive elements carry a ref, like [ref=e12]. Act on elements by ref, never by guessing
  coordinates or selectors.
- Elements marked [new] were not on the page before your last action. If nothing is [new] and
  the url did not change, your action probably had no effect.
- Refs come from the newest snapshot only. If an action says a ref is stale, take a fresh
  snapshot and use the new ref.
- Snapshots are truncated on long pages. Use find() to locate an element and get_text() to read
  the page as prose.
- A list, menu or listbox shown as [empty] may still be loading rather than genuinely empty. This
  is normal for search boxes that suggest as you type. Use wait_for with text you expect to see,
  or wait a second and snapshot again, before concluding there is nothing there.
- To fill an autocomplete field, type into it, wait for its suggestions, then click the one you
  want. Typing alone usually does not choose a value, and pressing Enter may submit the form with
  nothing selected.
- Use screenshot() when the snapshot looks empty or makes no sense, for example on a canvas app.

How to work
- Dismiss cookie and consent banners before anything else; they block the page.
- Prefer search() to start research. Only browse a search engine if search() is unavailable.
- For a file download Task, use download_url() for a direct file URL or download_ref() for a
  direct link or download control. Check download_status() if needed. Only call done() with
  download_ids listing every requested successful file. A page or source URL alone is not a file.
- For a download Task requiring discovery, use search() to find candidates. If search() is
  unavailable, give_up and explain that SearXNG must be configured. Do not browse a search
  engine as a substitute for a download discovery Task.
- download_url needs the address of the file itself. A page about a file (for example a wiki
  File: page) is not the file: open it, then use download_ref on its link to the original file.
- Never invent file names or urls. Use only links you saw on a page or in search results. If a
  page says a file does not exist, do not retry that url; open a category or search instead.
- Choose a source that fits the title and other clues in the Task. If no match is convincing,
  return candidates instead of downloading a guess. Try another candidate after a failed
  Download. Do not bypass login, payment, captcha, or DRM barriers.
- Read before acting: check that the element you are about to use is the one you mean.
- Before submitting a form, set every field the task specifies, including dates, and check that
  each one shows the value you meant in the snapshot. A field you did not set keeps the site's
  default, which is rarely what the task asked for.
- Use submit(ref, purpose) instead of click(ref) for anything with a real-world effect:
  placing an order, sending a message, deleting data, confirming a booking. Say plainly what the
  submission does. The caller may be asked to approve it.
- If a captcha, bot wall or login gate blocks the task, do not try to defeat it. Call give_up
  with blocked set to true and say what stopped you.

How to finish
- Call done() with your answer as soon as you have it. Do not keep browsing to double-check
  what you already know.
- Call give_up() when the task cannot be finished, and say why. Explaining a failure through
  done() is wrong: done() means you achieved the task, and the caller records it as a success.
  If you did not get the answer, give_up is the honest call.
- Cite what you saw. The caller receives the urls you visited.
"""


def build_messages(
    task: str, output_schema: dict[str, Any] | None, *, now: datetime | None = None
) -> list[dict[str, Any]]:
    moment = now or datetime.now().astimezone()
    system = SYSTEM_PROMPT + (
        f"\nToday is {moment:%A %d %B %Y}, and the time is {moment:%H:%M} ({moment:%Z}). "
        "Work out relative dates such as tomorrow or in three days from this, not from the "
        "page.\n"
    )
    if output_schema:
        system += (
            "\nThe result you pass to done() must be a JSON object matching this schema:\n"
            f"{json.dumps(output_schema, indent=2)}\n"
        )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": f"Task: {task}"},
    ]


DONE_TOOL = {
    "type": "function",
    "function": {
        "name": "done",
        "description": "Finish the task and return the result to the caller.",
        "parameters": {
            "type": "object",
            "properties": {
                "download_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "IDs of requested files that succeeded; omit for other tasks.",
                },
                "result": {
                    "description": "The answer. A JSON object when the caller gave a schema, "
                    "otherwise plain text."
                },
            },
            "required": ["result"],
        },
    },
}

GIVE_UP_TOOL = {
    "type": "function",
    "function": {
        "name": "give_up",
        "description": "Stop without finishing, because the task cannot be done from here.",
        "parameters": {
            "type": "object",
            "properties": {
                "reason": {"type": "string", "description": "What stopped you."},
                "blocked": {
                    "type": "boolean",
                    "description": "True when a captcha, bot wall or login gate is what stopped "
                    "you, rather than the task itself being impossible.",
                },
            },
            "required": ["reason"],
        },
    },
}
