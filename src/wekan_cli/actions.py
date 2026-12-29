"""The write commands: each one changes the board, reads the change back from a fresh export, and reports it.

Nothing here knows about typer or printing; ``cli.py`` turns a ``Change`` into output. Every function gets the board
as it was just read (``Board``), so lookups and checks (WIP limits, "already there") use live data.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

from wekan_cli.client import WekanClient
from wekan_cli.errors import NotFoundError, RefusedError, VerifyError, WekanError
from wekan_cli.models import Board, Card, Checklist, Item, WList
from wekan_cli.resolve import ItemMatch, find_checklist, find_items, find_label, find_list, find_swimlane

#: Title of the checklist ``add-item`` creates on a card without one.
DEFAULT_CHECKLIST = "Steps"

#: "1. Step" or "1) Step" renders as an ordered list in Wekan, so every item shows as "1." (use "(1) Step").
_MARKDOWN_NUMBER = re.compile(r"^\s*\d+[.)]\s")
_ITEM_NUMBER = re.compile(r"^\s*\(\s*(\d+)\s*\)")


@dataclass
class Change:
    """One change (or a no-op), as reported to the user.

    Attributes:
        card: The card number, or 0 for a change that isn't on a card (a new list).
        subject: What changed, e.g. ``"Steps: (2) Call the API"`` or ``"list"``.
        before: The old value (``None`` for something new).
        after: The new value.
        changed: False when nothing had to change (already ticked, already in that list).
        verified: True once a fresh export showed the new value.
        warnings: Things the user should know (soft WIP limit, Markdown-looking title).
    """

    card: int
    subject: str
    before: str | None
    after: str
    changed: bool = True
    verified: bool = False
    warnings: list[str] = field(default_factory=list[str])


def _card_path(board: Board, card: Card) -> str:
    return f"/api/boards/{board.id}/cards/{card.id}"


def _reread(client: WekanClient, board: Board) -> Board:
    return Board.from_export(client.export(board.id))


def _new_id(answer: Any) -> str:
    """The ``_id`` from a create's answer, or "" when there is none."""
    return str(cast(dict[str, Any], answer).get("_id", "")) if isinstance(answer, dict) else ""


def _item_state(finished: bool) -> str:
    return "done" if finished else "open"


def _find_item(board: Board, item_id: str) -> Item | None:
    return next((i for cl in board.checklists for i in cl.items if i.id == item_id), None)


def _is_after(board: Board, item: Item, previous_id: str) -> bool:
    """True when the item comes right after the other one on its checklist."""
    ids = next(([i.id for i in cl.items] for cl in board.checklists if cl.id == item.checklist_id), list[str]())
    return previous_id in ids and ids.index(item.id) == ids.index(previous_id) + 1


def _item_is(item_id: str, finished: bool) -> Callable[[Board], bool]:
    """A check: the item exists in a fresh export and has this state."""

    def check(fresh: Board) -> bool:
        item = _find_item(fresh, item_id)
        return item is not None and item.finished == finished

    return check


def _verify(changes: list[Change], checks: list[Callable[[Board], bool]], fresh: Board) -> None:
    """Mark changes verified, or raise ``VerifyError`` naming the ones a fresh export doesn't show."""
    failed: list[str] = []
    for change, check in zip(changes, checks, strict=True):
        change.verified = check(fresh)
        if change.changed and not change.verified:
            failed.append(f"#{change.card} {change.subject}" if change.card else change.subject)
    if failed:
        raise VerifyError("sent, but a fresh read doesn't show the change: " + ", ".join(failed))


# --- add-item -----------------------------------------------------------------------------------------------------


def _pick_checklist(board: Board, card: Card, name: str | None) -> tuple[Checklist | None, str]:
    """The checklist to add to, or None plus the title of the one to create."""
    if name is not None:
        found = find_checklist(board, card, name)
        return found, found.title if found else name
    checklists = board.checklists_of(card.id)
    if not checklists:
        return None, DEFAULT_CHECKLIST
    if len(checklists) > 1:
        titles = ", ".join(cl.title for cl in checklists)
        raise RefusedError(f"#{card.number} has several checklists ({titles}); pick one with --checklist")
    return checklists[0], checklists[0].title


def next_number(checklist: Checklist | None) -> int:
    """The next free ``(N)`` on a checklist: one more than the highest number in use, or 1."""
    numbers = [int(m.group(1)) for i in (checklist.items if checklist else ()) if (m := _ITEM_NUMBER.match(i.title))]
    return max(numbers, default=0) + 1


def _place_after(match: ItemMatch) -> float:
    """The ``sort`` that puts a new item right after this one: halfway to the next item, or one more than the last."""
    here = match.item.sort
    items = match.checklist.items
    index = items.index(match.item)
    following = items[index + 1] if index + 1 < len(items) else None
    if here is not None and following is None:
        return here + 1
    if here is not None and following is not None and following.sort is not None:
        middle = (here + following.sort) / 2
        if here < middle < following.sort:
            return middle
    raise RefusedError(f"no room after {match.item.title!r}: Wekan has no usable positions there; nothing added")


def add_item(
    client: WekanClient,
    board: Board,
    card: Card,
    text: str,
    done: bool = False,
    checklist_name: str | None = None,
    numbered: bool = False,
    after: str | None = None,
) -> Change:
    """Add an item to a card's checklist, creating the checklist when the card has none (or none by that name).

    Args:
        client: The API client.
        board: The board as just read.
        card: The card.
        text: The item title.
        done: Add it ticked.
        checklist_name: Which checklist; default: the card's only one, or a new "Steps".
        numbered: Put the next free ``(N)`` in front.
        after: Put it right after the item this matches (see ``resolve.find_items``), on that item's checklist.
            Default: at the end.

    Returns:
        The change, verified.

    Raises:
        NotFoundError: ``after`` matches nothing, or the named checklist to look on doesn't exist.
        AmbiguousError: ``after`` matches several items.
        RefusedError: The card has several checklists and none was named, or there's no room after that item.
        VerifyError: The item isn't in a fresh export, or not in the asked place.
    """
    body: dict[str, Any] = {}
    previous: ItemMatch | None = None
    if after is None:
        checklist, checklist_title = _pick_checklist(board, card, checklist_name)
    else:
        only = find_checklist(board, card, checklist_name) if checklist_name is not None else None
        if checklist_name is not None and only is None:
            raise NotFoundError(f"no checklist {checklist_name!r} on #{card.number}")
        (previous,) = find_items(board, card, [after], only=only)
        checklist, checklist_title = previous.checklist, previous.checklist.title
        body["sort"] = _place_after(previous)
    title = f"({next_number(checklist)}) {text}" if numbered else text
    change = Change(card.number, f"{checklist_title}: {title}", None, _item_state(done))
    change.warnings.extend(_markdown_warnings(title))
    if checklist is None:
        created = client.post(f"{_card_path(board, card)}/checklists", {"title": checklist_title})
        checklist_id = _new_id(created)
        if not checklist_id:
            raise VerifyError(f"#{card.number}: Wekan didn't return the new checklist's ID")
        change.warnings.append(f"created checklist {checklist_title!r}")
    else:
        checklist_id = checklist.id
    items_path = f"{_card_path(board, card)}/checklists/{checklist_id}/items"
    created = client.post(items_path, {"title": title} | body)
    item_id = _new_id(created)
    if not item_id:
        raise VerifyError(f"#{card.number}: Wekan didn't return the new item's ID")
    if done:
        client.put(f"{items_path}/{item_id}", {"isFinished": True})

    def check(fresh: Board) -> bool:
        item = _find_item(fresh, item_id)
        if item is None or item.title != title or item.finished != done:
            return False
        return previous is None or _is_after(fresh, item, previous.item.id)

    _verify([change], [check], _reread(client, board))
    return change


# --- tick ---------------------------------------------------------------------------------------------------------


def tick(
    client: WekanClient,
    board: Board,
    card: Card,
    patterns: list[str],
    undo: bool = False,
    all_matches: bool = False,
) -> list[Change]:
    """Tick (or untick) checklist items. Items already in the wanted state are reported, not sent.

    Args:
        client: The API client.
        board: The board as just read.
        card: The card.
        patterns: Match strings (see ``resolve.find_items``).
        undo: Untick instead.
        all_matches: Accept a pattern that fits several items.

    Returns:
        One change per matched item.

    Raises:
        NotFoundError: A pattern matches nothing.
        AmbiguousError: A pattern matches several items and ``all_matches`` is off.
        VerifyError: A fresh export doesn't show a change.
    """
    wanted = not undo
    changes: list[Change] = []
    checks: list[Callable[[Board], bool]] = []
    for match in find_items(board, card, patterns, all_matches):
        item = match.item
        change = Change(
            card.number,
            f"{match.checklist.title}: {item.title}",
            _item_state(item.finished),
            _item_state(wanted),
            changed=item.finished != wanted,
        )
        if change.changed:
            path = f"{_card_path(board, card)}/checklists/{match.checklist.id}/items/{item.id}"
            client.put(path, {"isFinished": wanted})
        changes.append(change)
        checks.append(_item_is(item.id, wanted))
    _verify(changes, checks, _reread(client, board))
    return changes


def _wip_check(board: Board, target: WList, over_wip: bool, verb: str) -> list[str]:
    """Refuse a card into a full hard-limited list (unless ``over_wip``); return a warning for a full list.

    The API ignores WIP limits, so the tool keeps to them, as the browser does for people.
    """
    if target.wip is None:
        return []
    count = len(board.cards_in(target.id))
    if count < target.wip.value:
        return []
    full = f"{target.title} is full ({count}/{target.wip.value}"
    if target.wip.hard and not over_wip:
        raise RefusedError(f"{full}, hard limit); finish a card there first, or use --over-wip")
    kind = f"hard limit, {verb} with --over-wip" if target.wip.hard else "soft limit"
    return [f"{full}, {kind})"]


# --- move ---------------------------------------------------------------------------------------------------------


def move(
    client: WekanClient,
    board: Board,
    card: Card,
    to_list: str,
    from_list: str | None = None,
    swimlane: str | None = None,
    over_wip: bool = False,
) -> Change:
    """Move a card to another list, keeping to the WIP limits (the API itself ignores them).

    Args:
        client: The API client.
        board: The board as just read.
        card: The card.
        to_list: Title of the target list.
        from_list: Only move when the card is in this list now.
        swimlane: Swimlane title, when the target title repeats across swimlanes.
        over_wip: Move into a full hard-limited list anyway (an exception someone OK'd).

    Returns:
        The change (``changed`` False when the card is already there).

    Raises:
        RefusedError: ``from_list`` doesn't match, or the target's hard WIP limit is reached.
        VerifyError: A fresh export doesn't show the card in the target list.
    """
    target = find_list(board, to_list, swimlane)
    current = board.list_by_id(card.list_id)
    current_title = current.title if current else card.list_id
    if from_list is not None:
        expected = find_list(board, from_list, swimlane)
        if expected.id != card.list_id:
            raise RefusedError(f"#{card.number} is in {current_title}, not in {expected.title}; nothing moved")
    change = Change(card.number, "list", current_title, target.title, changed=card.list_id != target.id)
    if not change.changed:
        change.verified = True
        return change
    change.warnings.extend(_wip_check(board, target, over_wip, "moved"))
    body: dict[str, str] = {"listId": target.id}
    if target.swimlane_id and target.swimlane_id != card.swimlane_id:
        body["swimlaneId"] = target.swimlane_id
    client.put(f"/api/boards/{board.id}/lists/{card.list_id}/cards/{card.id}", body)

    def check(fresh: Board) -> bool:
        moved = next((c for c in fresh.cards if c.id == card.id), None)
        return moved is not None and moved.list_id == target.id

    _verify([change], [check], _reread(client, board))
    return change


# --- describe -----------------------------------------------------------------------------------------------------


def _lines(text: str) -> str:
    count = len(text.strip().splitlines())
    return "empty" if count == 0 else f"{count} line{'s' if count != 1 else ''}"


def describe(client: WekanClient, board: Board, card: Card, text: str) -> Change:
    """Replace a card's description.

    Args:
        client: The API client.
        board: The board as just read.
        card: The card.
        text: The new description (Markdown).

    Returns:
        The change (``changed`` False when the text is the same), with line counts as before/after.

    Raises:
        NotFoundError: The card's list is gone (the card moved while this ran).
        VerifyError: A fresh export shows a different description.
    """
    new = text.rstrip()
    change = Change(card.number, "description", _lines(card.description), _lines(new))
    if card.description.rstrip() == new.rstrip():
        change.changed = False
        change.verified = True
        return change
    if board.list_by_id(card.list_id) is None:
        raise NotFoundError(f"#{card.number}: its list isn't on the board")
    # Wekan answers an empty description with 404 {"message": "Error"}; a single space clears it.
    client.put(f"/api/boards/{board.id}/lists/{card.list_id}/cards/{card.id}", {"description": new or " "})

    def check(fresh: Board) -> bool:
        updated = next((c for c in fresh.cards if c.id == card.id), None)
        return updated is not None and updated.description.rstrip() == new.rstrip()

    _verify([change], [check], _reread(client, board))
    return change


# --- rename, rename-item ------------------------------------------------------------------------------------------


def _new_title(title: str) -> str:
    """The title without surrounding spaces; an empty one is refused."""
    if not title.strip():
        raise RefusedError("the new title is empty; nothing renamed")
    return title.strip()


def _markdown_warnings(title: str) -> list[str]:
    """A warning when an item title would render as a numbered list."""
    if _MARKDOWN_NUMBER.match(title):
        return [f"{title!r} renders as a numbered list in Wekan (every item shows as 1.); use '(1) …'"]
    return []


def rename(client: WekanClient, board: Board, card: Card, title: str) -> Change:
    """Change a card's title.

    Args:
        client: The API client.
        board: The board as just read.
        card: The card.
        title: The new title.

    Returns:
        The change (``changed`` False when the card already has this title).

    Raises:
        RefusedError: The new title is empty.
        VerifyError: A fresh export shows a different title.
    """
    new = _new_title(title)
    change = Change(card.number, "title", card.title, new, changed=card.title != new)
    if not change.changed:
        change.verified = True
        return change
    client.put(f"/api/boards/{board.id}/lists/{card.list_id}/cards/{card.id}", {"title": new})

    def check(fresh: Board) -> bool:
        updated = next((c for c in fresh.cards if c.id == card.id), None)
        return updated is not None and updated.title == new

    _verify([change], [check], _reread(client, board))
    return change


def rename_item(client: WekanClient, board: Board, card: Card, pattern: str, title: str) -> Change:
    """Change a checklist item's title. It keeps its place and its state.

    Args:
        client: The API client.
        board: The board as just read.
        card: The card.
        pattern: Which item (see ``resolve.find_items``); it must match exactly one.
        title: The whole new title, including any ``(N)`` in front.

    Returns:
        The change (``changed`` False when the item already has this title), with a warning when the old title had
        an ``(N)`` and the new one doesn't.

    Raises:
        NotFoundError: No item matches.
        AmbiguousError: Several items match.
        RefusedError: The new title is empty.
        VerifyError: A fresh export shows a different title.
    """
    new = _new_title(title)
    (match,) = find_items(board, card, [pattern])
    old = match.item.title
    change = Change(card.number, match.checklist.title, old, new, changed=old != new)
    if not change.changed:
        change.verified = True
        return change
    change.warnings.extend(_markdown_warnings(new))
    if (number := _ITEM_NUMBER.match(old)) and not _ITEM_NUMBER.match(new):
        change.warnings.append(f"the new title has no number (the old one had ({number.group(1)}))")
    client.put(f"{_card_path(board, card)}/checklists/{match.checklist.id}/items/{match.item.id}", {"title": new})

    def check(fresh: Board) -> bool:
        item = _find_item(fresh, match.item.id)
        return item is not None and item.title == new

    _verify([change], [check], _reread(client, board))
    return change


# --- new-card -----------------------------------------------------------------------------------------------------


def new_card(
    client: WekanClient,
    board: Board,
    list_title: str,
    title: str,
    description: str = "",
    labels: list[str] | None = None,
    swimlane: str | None = None,
    force: bool = False,
    over_wip: bool = False,
) -> Change:
    """Create a card at the bottom of a list, with the logged-in account as its author.

    Args:
        client: The API client.
        board: The board as just read.
        list_title: The list to create it in.
        title: The card title.
        description: Its description (Markdown), or "".
        labels: Label names to put on it.
        swimlane: Swimlane title, when the list title repeats across swimlanes.
        force: Create it even when a card with this title exists.
        over_wip: Create it in a full hard-limited list anyway.

    Returns:
        The change; ``card`` holds the new card's number.

    Raises:
        RefusedError: A card with this title exists (without ``force``), or the list's hard WIP limit is reached.
        NotFoundError: The list or a label doesn't exist.
        VerifyError: The card isn't in a fresh export as asked.
    """
    target = find_list(board, list_title, swimlane)
    twin = next((c for c in board.cards if not c.archived and c.title.casefold() == title.strip().casefold()), None)
    if twin is not None and not force:
        raise RefusedError(f"#{twin.number} already has the title {title!r}; use --force to make a second one")
    label_ids = [find_label(board, name).id for name in labels or []]
    change = Change(0, title, None, target.title)
    change.warnings.extend(_wip_check(board, target, over_wip, "created"))
    lane_id = target.swimlane_id or next((s.id for s in board.swimlanes if not s.archived), "")
    body: dict[str, str] = {"title": title, "authorId": client.user_id, "swimlaneId": lane_id}
    if description.strip():
        body["description"] = description.rstrip()
    card_id = _new_id(client.post(f"/api/boards/{board.id}/lists/{target.id}/cards", body))
    if not card_id:
        raise VerifyError(f"{title!r}: Wekan didn't return the new card's ID")
    if label_ids:
        # POST ignores labelIds: set them with a PUT afterwards.
        client.put(f"/api/boards/{board.id}/lists/{target.id}/cards/{card_id}", {"labelIds": label_ids})

    def check(fresh: Board) -> bool:
        created = next((c for c in fresh.cards if c.id == card_id), None)
        if created is None:
            return False
        change.card = created.number  # Wekan numbers the card; known only after the read-back
        return created.title == title and created.list_id == target.id and set(created.label_ids) == set(label_ids)

    _verify([change], [check], _reread(client, board))
    return change


# --- archive ------------------------------------------------------------------------------------------------------


def archive(client: WekanClient, board: Board, card: Card, restore: bool = False, over_wip: bool = False) -> Change:
    """Archive a card, or bring an archived one back to its list.

    Args:
        client: The API client.
        board: The board as just read.
        card: The card.
        restore: Bring it back instead.
        over_wip: Restore into a full hard-limited list anyway.

    Returns:
        The change (``changed`` False when the card is already archived, or already on the board).

    Raises:
        RefusedError: The list to restore to is gone or archived, or its hard WIP limit is reached.
        VerifyError: A fresh export doesn't show the change.
    """
    home = board.list_by_id(card.list_id)
    home_title = home.title if home else "?"
    before, after = ("archived", home_title) if restore else (home_title, "archived")
    change = Change(card.number, "card", before, after, changed=card.archived == restore)
    if not change.changed:
        change.verified = True
        return change
    if restore:
        if home is None or home.archived:
            raise RefusedError(f"#{card.number}: its list isn't on the board any more; restore it in the browser")
        change.warnings.extend(_wip_check(board, home, over_wip, "restored"))
    action = "unarchive" if restore else "archive"
    client.post(f"/api/boards/{board.id}/lists/{card.list_id}/cards/{card.id}/{action}", {})

    def check(fresh: Board) -> bool:
        updated = next((c for c in fresh.cards if c.id == card.id), None)
        return updated is not None and updated.archived != restore

    _verify([change], [check], _reread(client, board))
    return change


# --- new-list -----------------------------------------------------------------------------------------------------


def new_lists(client: WekanClient, board: Board, titles: list[str], swimlane: str | None = None) -> list[Change]:
    """Create lists, in the order given. All titles are checked first, so a refusal creates nothing.

    Args:
        client: The API client.
        board: The board as just read.
        titles: The list titles.
        swimlane: Swimlane title; default: the board's only one.

    Returns:
        One change per list. The last one warns when Wekan has no position for the new lists (the API can't set it).

    Raises:
        NotFoundError: No such swimlane.
        AmbiguousError: The board has several swimlanes and none was named.
        RefusedError: A title is empty, given twice, or already on the board in that swimlane.
        VerifyError: A list isn't in a fresh export.
    """
    lane = find_swimlane(board, swimlane)
    # A list without a swimlane ID is shared by every swimlane.
    taken = {
        lst.title.casefold(): lst.title
        for lst in board.lists
        if not lst.archived and (lane is None or lst.swimlane_id in ("", lane.id))
    }
    names = [t.strip() for t in titles]
    for name in names:
        if not name:
            raise RefusedError("a list title is empty; nothing created")
        if name.casefold() in taken:
            raise RefusedError(f"list {taken[name.casefold()]!r} exists already or was given twice; nothing created")
        taken[name.casefold()] = name
    changes: list[Change] = []
    ids: list[str] = []
    for name in names:
        body = {"title": name} | ({"swimlaneId": lane.id} if lane else {})
        try:
            list_id = _new_id(client.post(f"/api/boards/{board.id}/lists", body))
            if not list_id:
                raise VerifyError("Wekan didn't return the new list's ID")
        except WekanError as exc:
            done = ", ".join(c.subject for c in changes) or "none"
            raise type(exc)(f"{name!r}: {exc} (created before this: {done})") from None
        ids.append(list_id)
        changes.append(Change(0, f"list {name}", None, lane.title if lane else board.title))

    def exists(list_id: str, name: str) -> Callable[[Board], bool]:
        def check(fresh: Board) -> bool:
            found = fresh.list_by_id(list_id)
            return found is not None and found.title == name

        return check

    fresh = _reread(client, board)
    _verify(changes, [exists(i, n) for i, n in zip(ids, names, strict=True)], fresh)
    if any(not lst.positioned for lst in fresh.lists if lst.id in ids):
        changes[-1].warnings.append("the API can't set the order of lists; check it in the browser and drag if needed")
    return changes


# --- label --------------------------------------------------------------------------------------------------------


def label(client: WekanClient, board: Board, card: Card, name: str, remove: bool = False) -> Change:
    """Put a label on a card, or take it off. The other labels stay (Wekan replaces the whole set on a ``PUT``).

    Args:
        client: The API client.
        board: The board as just read.
        card: The card.
        name: The label name (or colour, for a label without a name).
        remove: Take the label off instead.

    Returns:
        The change (``changed`` False when the card already has, or lacks, the label).

    Raises:
        NotFoundError: No such label on the board.
        VerifyError: A fresh export shows a different set of labels.
    """
    found = find_label(board, name)
    has = found.id in card.label_ids
    change = Change(
        card.number, f"label {found.name or found.color}", "on" if has else "off", "off" if remove else "on"
    )
    change.changed = has == remove
    if not change.changed:
        change.verified = True
        return change
    new_ids = [i for i in card.label_ids if i != found.id] if remove else [*card.label_ids, found.id]
    client.put(f"/api/boards/{board.id}/lists/{card.list_id}/cards/{card.id}", {"labelIds": new_ids})

    def check(fresh: Board) -> bool:
        updated = next((c for c in fresh.cards if c.id == card.id), None)
        return updated is not None and set(updated.label_ids) == set(new_ids)

    _verify([change], [check], _reread(client, board))
    return change


# --- delete-item --------------------------------------------------------------------------------------------------


def delete_item(client: WekanClient, board: Board, card: Card, pattern: str, yes: bool = False) -> Change:
    """Delete one checklist item. Wekan's delete is a hard delete, so it needs ``yes``.

    Args:
        client: The API client.
        board: The board as just read.
        card: The card.
        pattern: Which item (see ``resolve.find_items``); it must match exactly one.
        yes: Really delete. Without it, nothing is sent and the refusal names the item.

    Returns:
        The change.

    Raises:
        NotFoundError: No item matches.
        AmbiguousError: Several items match.
        RefusedError: ``yes`` wasn't given.
        VerifyError: The item is still in a fresh export.
    """
    (match,) = find_items(board, card, [pattern])
    subject = f"{match.checklist.title}: {match.item.title}"
    if not yes:
        raise RefusedError(f"would delete #{card.number} {subject} (it can't be restored); add --yes to delete it")
    change = Change(card.number, subject, _item_state(match.item.finished), "deleted")
    client.delete(f"{_card_path(board, card)}/checklists/{match.checklist.id}/items/{match.item.id}")
    _verify([change], [lambda fresh: _find_item(fresh, match.item.id) is None], _reread(client, board))
    return change
