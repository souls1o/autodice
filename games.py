import asyncio
import random
import re

import discord

import config
from forms import is_cf_command, is_roll_command, member_has_listen_role
from message_queue import send_channel
from postgame import apply_hold_after_confirm, end_game, payout_winnings_if_any
from state import save_session_from_form
from notifications import notify_admin_game_started

DA_HOOD_BOT_ID = 1200925985999171706
ROLL_EMBED_PATTERN = re.compile(r"(\d+)\s*(?:&|\+)\s*(\d+)")
_score_locks = {}


def _score_lock(channel_id):
    lock = _score_locks.get(channel_id)
    if lock is None:
        lock = asyncio.Lock()
        _score_locks[channel_id] = lock
    return lock


async def get_ticket_channel(bot, form, fallback=None):
    if bot is None:
        return fallback
    channel = bot.get_channel(form["ticket_channel_id"])
    if channel is None:
        channel = await bot.fetch_channel(form["ticket_channel_id"])
    return channel


def is_bot_turn(state):
    return state["current_player"] in ("me", "@gengardicer")


def current_player_key(state):
    return "me" if is_bot_turn(state) else "you"


def other_player_key(player):
    return "you" if player == "me" else "me"


async def get_roll_command_before_embed(
    channel, embed_message, *, initiator_id=None, exclude_author_id=None, after_message_id=None
):
    async for msg in channel.history(limit=50, before=embed_message):
        if not is_roll_command(msg.content):
            continue
        if after_message_id and msg.id <= after_message_id:
            continue
        if exclude_author_id and msg.author.id == exclude_author_id:
            continue
        if initiator_id and msg.author.id != initiator_id:
            continue
        return msg
    return None


def _is_cf_mm(form, author):
    """Accept -cf from the game confirmer, funds recipient, or any listen-role MM."""
    uid = getattr(author, "id", None)
    if uid is None:
        return False
    confirmer = form.get("game_confirmer_user_id")
    if confirmer and int(uid) == int(confirmer):
        return True
    recipient = form.get("funds_recipient_id")
    if recipient and int(uid) == int(recipient):
        return True
    return member_has_listen_role(author)


def _cf_cmd_queue(state):
    """FIFO of unmatched MM -cf message ids. Migrates legacy single-slot fields."""
    queue = state.setdefault("pending_cf_cmd_ids", [])
    consumed = state.get("consumed_cf_cmd_ids") or set()
    for key in ("pending_cf_cmd_id", "queued_cf_cmd_id"):
        old = state.pop(key, None)
        if old and old not in consumed and old not in queue:
            queue.append(old)
    return queue


def _cf_embed_queue(state):
    return state.setdefault("queued_cf_embeds", [])


def _queue_cf_command(state, cmd_id):
    consumed = state.setdefault("consumed_cf_cmd_ids", set())
    if cmd_id in consumed:
        return False
    queue = _cf_cmd_queue(state)
    if cmd_id not in queue:
        queue.append(cmd_id)
    state["waiting_for_embed"] = True
    return True


def _queue_cf_embed(state, message_id, flip):
    consumed = state.setdefault("consumed_embed_ids", set())
    if message_id in consumed:
        return False
    queue = _cf_embed_queue(state)
    if any(item.get("id") == message_id for item in queue):
        return False
    queue.append({"id": message_id, "flip": flip})
    return True


def note_mm_cf_command(message, form):
    """Queue every MM -cf. Multiple flips before embeds are all kept in order."""
    state = form.get("game_state") or {}
    if state.get("game_type") != "coinflip":
        return False
    if not is_cf_command(message.content):
        return False
    if not _is_cf_mm(form, message.author):
        return False
    _queue_cf_command(state, message.id)
    return True


async def after_cf_command_registered(channel, form, bot_user, bot):
    """Pair queued -cf commands with any embeds already sitting in memory."""
    await drain_cf_pairs(channel, form, bot_user, bot)


def _cf_embed_text(message):
    parts = []
    for embed in message.embeds or []:
        parts.extend([embed.title or "", embed.description or ""])
        for field in embed.fields:
            parts.extend([field.name or "", field.value or ""])
        if embed.footer and embed.footer.text:
            parts.append(embed.footer.text)
        if embed.author and embed.author.name:
            parts.append(embed.author.name)
    return " ".join(parts).lower()


def parse_cf_flip(message):
    """Return 'heads' or 'tails' from a CF embed, or None."""
    if not message.embeds:
        return None
    for embed in message.embeds:
        for field in embed.fields:
            name = (field.name or "").lower()
            if any(k in name for k in ("result", "winner", "outcome", "side", "landed")):
                value = (field.value or "").lower()
                if re.search(r"\bheads\b", value) and not re.search(r"\btails\b", value):
                    return "heads"
                if re.search(r"\btails\b", value) and not re.search(r"\bheads\b", value):
                    return "tails"
                match = re.search(r"\b(heads|tails)\b", value)
                if match:
                    return match.group(1)
    text = _cf_embed_text(message)
    winner = re.search(
        r"(?:winner|won|result|landed(?:\s+on)?|flipped|side)\s*[:\-]?\s*\*?\*?(heads|tails)",
        text,
    )
    if winner:
        return winner.group(1)
    has_heads = bool(re.search(r"\bheads\b", text))
    has_tails = bool(re.search(r"\btails\b", text))
    if has_heads and not has_tails:
        return "heads"
    if has_tails and not has_heads:
        return "tails"
    bold = re.findall(r"\*\*(heads|tails)\*\*", text)
    if len(bold) == 1:
        return bold[0]
    found = re.findall(r"\b(heads|tails)\b", text)
    if found:
        return found[-1]
    return None


async def trigger_bot_roll(roll_channel, form, bot_user):
    state = form["game_state"]
    # Lock immediately so overlapping calls / embeds can't double-roll
    if state.get("bot_roll_in_flight"):
        return

    state["bot_roll_in_flight"] = True
    state["waiting_for_embed"] = True
    state["roll_initiator_id"] = bot_user.id
    state["pending_bot_roll_cmd_id"] = None
    try:
        await asyncio.sleep(0.25)
        # Re-check game still active and still our turn to send
        if "game_state" not in form or form["game_state"] is not state:
            return
        if state.get("scoring"):
            return
        hype = random.choice(config.ROLL_HYPE_MESSAGES)
        sent = await send_channel(roll_channel, f"-roll {hype}")
        state["waiting_for_embed"] = True
        state["roll_initiator_id"] = bot_user.id
        if sent is not None:
            state["pending_bot_roll_cmd_id"] = sent.id
    finally:
        state["bot_roll_in_flight"] = False


def _queue_user_roll(state, message_id):
    if message_id in state.get("consumed_roll_cmd_ids", set()):
        return
    pending = state.setdefault("pending_roll_message_ids", [])
    queued = state.setdefault("queued_user_roll_ids", [])
    if message_id not in pending and message_id not in queued:
        queued.append(message_id)


def _accept_user_roll(state, message_id, ticket_user_id):
    if message_id in state.get("consumed_roll_cmd_ids", set()):
        return
    pending = state.setdefault("pending_roll_message_ids", [])
    state.setdefault("pending_user_embeds", 0)
    if message_id not in pending:
        pending.append(message_id)
        state["pending_user_embeds"] += 1
    state["waiting_for_embed"] = True
    state["roll_initiator_id"] = ticket_user_id


def _user_can_accept_rolls(state, bot_user_id):
    if state.get("scoring"):
        return False
    if state.get("bot_roll_in_flight"):
        return False
    if state.get("awaiting_user_after_bot") or state.get("pending_bot_total") is not None:
        # One user roll at a time when pairing against a pending bot total
        if state.get("pending_user_embeds", 0) > 0:
            return False
        return True
    if not is_bot_turn(state):
        waiting = state.get("waiting_for_embed")
        initiator = state.get("roll_initiator_id")
        if waiting and initiator == bot_user_id:
            return False
        # Don't stack multiple pending embeds for the same pair — queue extras
        if state.get("pending_user_embeds", 0) > 0:
            return False
        return True
    waiting = state.get("waiting_for_embed")
    initiator = state.get("roll_initiator_id")
    return bool(waiting and initiator != bot_user_id)


def _try_activate_queued_user_rolls(state, ticket_user_id, bot_user_id):
    queue = state.get("queued_user_roll_ids", [])
    if not queue or not _user_can_accept_rolls(state, bot_user_id):
        return
    while queue and _user_can_accept_rolls(state, bot_user_id):
        roll_id = queue.pop(0)
        _accept_user_roll(state, roll_id, ticket_user_id)


def _consume_user_roll_cmd(state, cmd_id):
    state.setdefault("consumed_roll_cmd_ids", set()).add(cmd_id)
    pending = state.get("pending_roll_message_ids", [])
    if cmd_id in pending:
        pending.remove(cmd_id)
        if state.get("pending_user_embeds", 0) > 0:
            state["pending_user_embeds"] -= 1
    queued = state.get("queued_user_roll_ids", [])
    if cmd_id in queued:
        queued.remove(cmd_id)


def _stash_prefetched_user_total(state, cmd_id, total):
    """Keep out-of-turn user embed totals across score/reset so bot can answer them."""
    if cmd_id in state.get("consumed_roll_cmd_ids", set()):
        return
    _queue_user_roll(state, cmd_id)
    prefs = state.setdefault("prefetched_user_totals", [])
    if any(p["cmd_id"] == cmd_id for p in prefs):
        return
    prefs.append({"cmd_id": cmd_id, "total": total})


def _take_prefetched_user_total(state, cmd_id=None):
    prefs = state.get("prefetched_user_totals", [])
    if not prefs:
        return None
    if cmd_id is None:
        entry = prefs.pop(0)
    else:
        entry = None
        for i, item in enumerate(prefs):
            if item["cmd_id"] == cmd_id:
                entry = prefs.pop(i)
                break
        if entry is None:
            return None
    queued = state.get("queued_user_roll_ids", [])
    if entry["cmd_id"] in queued:
        queued.remove(entry["cmd_id"])
    return entry["total"]


async def handle_user_roll(message, form, bot_user):
    state = form["game_state"]
    ticket_user_id = form["ticket_user_id"]
    if message.author.id != ticket_user_id:
        return

    # Pre-confirm -rolls (at/before game-start watermark) are never accepted.
    if message.id <= _roll_cmd_floor_id(state):
        return

    # Both sides already rolled and score is posting — queue for the next round.
    if state.get("scoring"):
        if not form.get("match_settled"):
            _queue_user_roll(state, message.id)
        return

    if _user_can_accept_rolls(state, bot_user.id):
        _accept_user_roll(state, message.id, ticket_user_id)
        return

    # Player rolled while self is still sending/awaiting its casino embed.
    # Queue it so bot-first pairing activates after the bot embed lands —
    # do NOT drop these (send-queue delay used to make them vanish).
    waiting_on_bot = (
        state.get("bot_roll_in_flight")
        or state.get("pending_bot_roll_cmd_id") is not None
        or (
            state.get("waiting_for_embed")
            and state.get("roll_initiator_id") == bot_user.id
        )
        or (
            is_bot_turn(state)
            and state.get("pending_bot_total") is None
            and not state.get("awaiting_user_after_bot")
        )
    )
    if waiting_on_bot and not form.get("match_settled"):
        _queue_user_roll(state, message.id)


def _reset_round_state(state, ticket_user_id=None, bot_user_id=None):
    # Preserve queued_user_roll_ids / prefetched_user_totals — rolls sent while
    # the previous pair was scoring belong to the upcoming round.
    state["user_totals_queue"] = []
    state["pending_user_embeds"] = 0
    state["pending_roll_message_ids"] = []
    state["bot_rolls_remaining"] = 0
    state["pending_bot_total"] = None
    state["awaiting_user_after_bot"] = False
    state.pop("bot_first_embed_id", None)
    state["pending_bot_roll_cmd_id"] = None
    state["waiting_for_embed"] = False
    state["roll_initiator_id"] = None
    state["bot_roll_in_flight"] = False
    state["current_player"] = state["first_player"]


async def _drain_prefetched_for_pending(roll_channel, form, bot_user, bot):
    """If a queued next-round roll already has its embed, apply it now."""
    state = form.get("game_state")
    if not state or form.get("match_settled"):
        return False

    pending_bot_total = state.get("pending_bot_total")
    pending_ids = state.get("pending_roll_message_ids", [])
    if pending_bot_total is not None and pending_ids:
        cmd_id = pending_ids[0]
        total = _take_prefetched_user_total(state, cmd_id)
        if total is None:
            return False
        state["pending_bot_total"] = None
        state["awaiting_user_after_bot"] = False
        state.pop("bot_first_embed_id", None)
        state["pending_user_embeds"] = 0
        state["user_totals_queue"] = []
        state["waiting_for_embed"] = False
        _consume_user_roll_cmd(state, cmd_id)
        await _score_pair(roll_channel, form, bot_user, bot, pending_bot_total, total)
        return True

    if pending_ids and not is_bot_turn(state) and pending_bot_total is None:
        cmd_id = pending_ids[0]
        total = _take_prefetched_user_total(state, cmd_id)
        if total is None:
            return False
        _consume_user_roll_cmd(state, cmd_id)
        state["user_totals_queue"].append(total)
        if state.get("pending_user_embeds", 0) > 0:
            state["waiting_for_embed"] = True
            state["roll_initiator_id"] = form["ticket_user_id"]
            return True
        state["waiting_for_embed"] = False
        state["bot_rolls_remaining"] = len(state["user_totals_queue"])
        await trigger_bot_roll(roll_channel, form, bot_user)
        return True

    return False


async def _start_next_round(roll_channel, form, bot_user, bot):
    """After a scored pair: resume turn order and apply any rolls queued mid-score."""
    if "game_state" not in form:
        return
    state = form["game_state"]
    state["current_player"] = state["first_player"]
    ticket_user_id = form["ticket_user_id"]

    if is_bot_turn(state):
        await do_next_roll(roll_channel, form, bot_user, bot)
        return

    _try_activate_queued_user_rolls(state, ticket_user_id, bot_user.id)
    await _drain_prefetched_for_pending(roll_channel, form, bot_user, bot)


def _apply_bot_roll_bonus(me_total, gamemode, roll_mode):
    """House roll bonus — plus1: +1 normal, -1 crazy (e.g. 3&4 → 8 / 6)."""
    if gamemode == "plus1":
        return me_total - 1 if roll_mode == "crazy" else me_total + 1
    return me_total


def _pair_winner(me_total, you_total, gamemode, roll_mode):
    if gamemode in ("7s", "7s_ties") and (me_total == 7 or you_total == 7):
        return "me"
    if gamemode in ("ties", "7s_ties") and me_total == you_total:
        return "me"
    if me_total == you_total:
        return None
    if roll_mode == "crazy":
        return "me" if me_total < you_total else "you"
    return "me" if me_total > you_total else "you"


async def _score_pair(roll_channel, form, bot_user, bot, me_total, you_total, *, continue_batch=False):
    if form.get("match_settled") or "game_state" not in form:
        return True
    state = form["game_state"]
    # Mark scoring before any await so a next-round -roll during score fetch is queued.
    state["scoring"] = True
    ticket_channel = await get_ticket_channel(bot, form, fallback=roll_channel)
    lock = _score_lock(getattr(ticket_channel, "id", None) or form.get("ticket_channel_id") or 0)

    async with lock:
        if form.get("match_settled") or form.get("game_state") is not state:
            return True

        state["scoring"] = True
        try:
            me_total = _apply_bot_roll_bonus(me_total, state["gamemode"], state["mode"])
            winner = _pair_winner(me_total, you_total, state["gamemode"], state["mode"])

            if winner == "me":
                state["self_score"] += 1
            elif winner == "you":
                state["adder_score"] += 1

            first_to = state["first_to"]
            if state["self_score"] >= first_to or state["adder_score"] >= first_to:
                await send_channel(ticket_channel, f"`{state['self_score']}-{state['adder_score']}`")
                self_won = state["self_score"] >= first_to
                await end_game(ticket_channel, form, self_won, bot_user, bot)
                return True

            if continue_batch:
                await send_channel(ticket_channel, f"`{state['self_score']}-{state['adder_score']}`")
                return False

            # Post score while still scoring-locked so mid-score rolls are ignored
            await send_channel(ticket_channel, f"`{state['self_score']}-{state['adder_score']}`")
            _reset_round_state(state)
            state["scoring"] = False
            # Release lock before starting next roll so bot embed can score.
        finally:
            if form.get("game_state") is state and not form.get("match_settled"):
                state["scoring"] = False

    if form.get("match_settled") or "game_state" not in form:
        return True
    if not continue_batch:
        await _start_next_round(roll_channel, form, bot_user, bot)
    return False


async def do_next_roll(roll_channel, form, bot_user, bot):
    state = form["game_state"]
    if state.get("game_type") != "dice":
        return
    if state.get("waiting_for_embed") or state.get("bot_roll_in_flight") or state.get("scoring"):
        return
    if is_bot_turn(state):
        await trigger_bot_roll(roll_channel, form, bot_user)


def parse_roll_from_embed(message):
    if not message.embeds:
        return None
    embed = message.embeds[0]
    parts = [embed.description or "", embed.title or ""]
    for field in embed.fields:
        parts.append(field.name or "")
        parts.append(field.value or "")
    for text in parts:
        for match in ROLL_EMBED_PATTERN.finditer(text):
            # Skip "6&6" etc. echoed from `-roll 6&6` hype, not the dice result.
            prefix = text[max(0, match.start() - 12):match.start()].lower()
            if "-roll" in prefix:
                continue
            return int(match.group(1)), int(match.group(2))
    return None


def _next_expected_user_roll_id(state):
    """Oldest unconsumed accepted user -roll we are waiting on."""
    consumed = state.get("consumed_roll_cmd_ids", set())
    for rid in state.get("pending_roll_message_ids", []):
        if rid not in consumed:
            return rid
    return None


def _roll_cmd_floor_id(state):
    """Message ids at/before this are pre-confirm and must never pair."""
    return int(state.get("roll_cmd_floor_id") or 0)


async def _channel_latest_message_id(channel):
    async for msg in channel.history(limit=1):
        return msg.id
    return 0


async def _find_nearest_roll_cmd(channel, embed_message, *, after_id=0):
    """Nearest -roll command before this embed (any author), after the game floor."""
    floor = int(after_id or 0)
    async for msg in channel.history(limit=50, before=embed_message):
        if floor and msg.id <= floor:
            break
        if is_roll_command(msg.content):
            return msg
    return None


async def _find_cmd_before_embed(channel, embed_message, cmd_id, *, after_id=0):
    """Return the -roll message with cmd_id if it sits before this embed and after floor."""
    if not cmd_id:
        return None
    floor = int(after_id or 0)
    if floor and cmd_id <= floor:
        return None
    async for msg in channel.history(limit=50, before=embed_message):
        if floor and msg.id <= floor:
            break
        if msg.id == cmd_id:
            return msg if is_roll_command(msg.content) else None
    return None


async def _roll_cmd_from_reference(channel, embed_message, *, after_id=0):
    """Prefer Discord reply reference when the casino bot replies to -roll."""
    ref = getattr(embed_message, "reference", None)
    if ref is None:
        return None
    ref_id = getattr(ref, "message_id", None)
    if not ref_id:
        return None
    floor = int(after_id or 0)
    if floor and ref_id <= floor:
        return None
    resolved = getattr(ref, "resolved", None)
    if resolved is not None and not isinstance(resolved, discord.DeletedReferencedMessage):
        if is_roll_command(getattr(resolved, "content", None)):
            return resolved
        return None
    try:
        msg = await channel.fetch_message(ref_id)
    except (discord.NotFound, discord.HTTPException):
        return None
    return msg if is_roll_command(msg.content) else None


async def _find_user_roll_cmd(channel, embed_message, form):
    """Map a dice embed to the correct user -roll using FIFO, not most-recent."""
    state = form["game_state"]
    expected_id = _next_expected_user_roll_id(state)
    ticket_user_id = form["ticket_user_id"]
    bot_first_id = state.get("bot_first_embed_id")
    floor = _roll_cmd_floor_id(state)

    if expected_id is not None:
        if floor and expected_id <= floor:
            return None
        async for msg in channel.history(limit=50, before=embed_message):
            if floor and msg.id <= floor:
                break
            if msg.id == expected_id:
                return msg if is_roll_command(msg.content) else None
        return None

    candidates = []
    async for msg in channel.history(limit=50, before=embed_message):
        if floor and msg.id <= floor:
            break
        if bot_first_id and msg.id <= bot_first_id:
            break
        if not is_roll_command(msg.content):
            continue
        if msg.author.id != ticket_user_id:
            continue
        if msg.id in state.get("consumed_roll_cmd_ids", set()):
            continue
        candidates.append(msg)
    return candidates[-1] if candidates else None


async def _resolve_roll_cmd_for_embed(channel, embed_message, form, bot_user):
    """
    Bind a dice embed to the -roll that caused it.

    Prefer: reply reference → closer of (pending bot -roll, FIFO user pending)
    → nearest after the game-start floor. Pre-confirm -rolls are never eligible.
    """
    state = form["game_state"]
    floor = _roll_cmd_floor_id(state)
    ticket_user_id = form["ticket_user_id"]

    ref_cmd = await _roll_cmd_from_reference(channel, embed_message, after_id=floor)
    if ref_cmd is not None:
        return ref_cmd

    pending_bot_id = state.get("pending_bot_roll_cmd_id")
    bot_cmd = None
    if pending_bot_id is not None:
        bot_cmd = await _find_cmd_before_embed(
            channel, embed_message, pending_bot_id, after_id=floor
        )

    user_cmd = await _find_user_roll_cmd(channel, embed_message, form)

    # When both are in flight, the nearer -roll (higher snowflake) owns the embed.
    if user_cmd is not None and bot_cmd is not None:
        return bot_cmd if bot_cmd.id > user_cmd.id else user_cmd
    if bot_cmd is not None:
        return bot_cmd
    if user_cmd is not None:
        return user_cmd

    nearest = await _find_nearest_roll_cmd(channel, embed_message, after_id=floor)
    if nearest is None:
        return None
    if nearest.author.id not in (ticket_user_id, bot_user.id):
        return None
    return nearest


async def handle_roll_embed(message, form, bot_user, bot):
    state = form["game_state"]
    state.setdefault("consumed_embed_ids", set())
    state.setdefault("consumed_roll_cmd_ids", set())
    if message.id in state["consumed_embed_ids"]:
        return
    if not message.author.bot or not message.embeds:
        return

    rolls = parse_roll_from_embed(message)
    if not rolls:
        return

    # Claim immediately so concurrent handlers can't double-process after await
    state["consumed_embed_ids"].add(message.id)

    ticket_user_id = form["ticket_user_id"]
    total = rolls[0] + rolls[1]
    state.setdefault("user_totals_queue", [])
    state.setdefault("pending_user_embeds", 0)
    state.setdefault("bot_rolls_remaining", 0)
    state.setdefault("prefetched_user_totals", [])
    state.setdefault("queued_user_roll_ids", [])

    cmd = await _resolve_roll_cmd_for_embed(message.channel, message, form, bot_user)
    if not cmd or cmd.id <= _roll_cmd_floor_id(state):
        state["consumed_embed_ids"].discard(message.id)
        return

    # HARD RULE: whose -roll caused this embed decides the path.
    # A player embed must NEVER be scored as the bot's point.
    if cmd.author.id == ticket_user_id:
        await _handle_user_roll_embed(message, form, bot_user, bot, cmd, total)
        return
    if cmd.author.id == bot_user.id:
        await _handle_bot_roll_embed(message, form, bot_user, bot, cmd, total)
        return

    state["consumed_embed_ids"].discard(message.id)


async def _handle_user_roll_embed(message, form, bot_user, bot, cmd, total):
    state = form["game_state"]
    ticket_user_id = form["ticket_user_id"]

    if form.get("match_settled"):
        return

    # Pre-confirm -rolls are never part of this match.
    if cmd.id <= _roll_cmd_floor_id(state):
        return

    # Embed arrived while previous pair is scoring, or for a roll queued for
    # the next round — stash total so we can apply it after score/reset.
    if state.get("scoring") or cmd.id in state.get("queued_user_roll_ids", []):
        _stash_prefetched_user_total(state, cmd.id, total)
        return

    # Pair against a pending bot-first total (only accepted/pending rolls).
    pending_bot_total = state.get("pending_bot_total")
    pending_ids = state.get("pending_roll_message_ids", [])
    if pending_bot_total is not None:
        if cmd.id not in pending_ids:
            if cmd.id in state.get("queued_user_roll_ids", []):
                _stash_prefetched_user_total(state, cmd.id, total)
            return
        state["pending_bot_total"] = None
        state["awaiting_user_after_bot"] = False
        state.pop("bot_first_embed_id", None)
        state["pending_user_embeds"] = 0
        state["user_totals_queue"] = []
        state["waiting_for_embed"] = False
        _consume_user_roll_cmd(state, cmd.id)
        await _score_pair(message.channel, form, bot_user, bot, pending_bot_total, total)
        return

    # Waiting on OUR bot embed, or player rolled while it is bot's turn — ignore.
    waiting_on_bot = (
        state.get("waiting_for_embed")
        and state.get("roll_initiator_id") == bot_user.id
    ) or state.get("bot_roll_in_flight") or bool(state.get("pending_bot_roll_cmd_id"))

    out_of_turn = (
        is_bot_turn(state)
        and state.get("pending_bot_total") is None
        and not state.get("awaiting_user_after_bot")
        and cmd.id not in pending_ids
    )

    if waiting_on_bot or out_of_turn or cmd.id not in pending_ids:
        # Only keep totals for rolls we already queued for the next round.
        if cmd.id in state.get("queued_user_roll_ids", []):
            _stash_prefetched_user_total(state, cmd.id, total)
        return

    # Legitimate user-first roll for this round
    _consume_user_roll_cmd(state, cmd.id)
    state["user_totals_queue"].append(total)

    if state.get("pending_user_embeds", 0) > 0:
        state["waiting_for_embed"] = True
        state["roll_initiator_id"] = ticket_user_id
        return

    state["waiting_for_embed"] = False
    state["bot_rolls_remaining"] = len(state["user_totals_queue"])
    await trigger_bot_roll(message.channel, form, bot_user)


async def _handle_bot_roll_embed(message, form, bot_user, bot, cmd, total):
    state = form["game_state"]
    if form.get("match_settled") or state.get("scoring"):
        return

    # Pre-confirm -rolls are never part of this match.
    if cmd.id <= _roll_cmd_floor_id(state):
        return

    # Only accept the embed for the -roll we actually just sent
    pending_cmd_id = state.get("pending_bot_roll_cmd_id")
    if pending_cmd_id is not None and cmd.id != pending_cmd_id:
        # Stale bot -roll from an earlier round — ignore
        return
    if pending_cmd_id is None and not (
        state.get("waiting_for_embed") and state.get("roll_initiator_id") == bot_user.id
    ) and not state.get("user_totals_queue"):
        # Not expecting a bot embed right now
        return

    state["pending_bot_roll_cmd_id"] = None

    # Match against user totals (user went first this round)
    if state["user_totals_queue"]:
        you_total = state["user_totals_queue"].pop(0)
        state["bot_rolls_remaining"] = max(0, state.get("bot_rolls_remaining", 1) - 1)
        state["waiting_for_embed"] = False
        remaining = state["bot_rolls_remaining"]
        game_over = await _score_pair(
            message.channel, form, bot_user, bot, total, you_total, continue_batch=remaining > 0
        )
        if game_over:
            return
        if remaining > 0:
            await trigger_bot_roll(message.channel, form, bot_user)
        return

    # Bot went first — hold until an on-turn user embed
    state["pending_bot_total"] = total
    state["bot_first_embed_id"] = message.id
    state["awaiting_user_after_bot"] = True
    state["pending_user_embeds"] = 0
    state["user_totals_queue"] = []
    state["current_player"] = "you"
    state["waiting_for_embed"] = False

    # Activate any -rolls the player sent while the prior round was scoring.
    _try_activate_queued_user_rolls(state, form["ticket_user_id"], bot_user.id)
    await _drain_prefetched_for_pending(message.channel, form, bot_user, bot)


async def handle_coinflip_embed(message, form, bot_user, bot):
    """Queue a Heads/Tails embed and immediately pair it with queued -cf commands."""
    state = form.get("game_state") or {}
    if state.get("game_type") != "coinflip":
        return
    flip = parse_cf_flip(message)
    if not flip:
        return
    _queue_cf_embed(state, message.id, flip)
    await drain_cf_pairs(message.channel, form, bot_user, bot)


def _take_cf_pair(state):
    """Pop the next unmatched (-cf, embed) pair, skipping already-consumed ids."""
    cmds = _cf_cmd_queue(state)
    embeds = _cf_embed_queue(state)
    consumed_cmds = state.setdefault("consumed_cf_cmd_ids", set())
    consumed_embeds = state.setdefault("consumed_embed_ids", set())
    while cmds and cmds[0] in consumed_cmds:
        cmds.pop(0)
    while embeds and embeds[0].get("id") in consumed_embeds:
        embeds.pop(0)
    if not cmds or not embeds:
        return None
    cmd_id = cmds.pop(0)
    item = embeds.pop(0)
    consumed_cmds.add(cmd_id)
    consumed_embeds.add(item["id"])
    return cmd_id, item["flip"]


async def drain_cf_pairs(channel, form, bot_user, bot):
    """
    Score every queued -cf/embed pair in order.
    All currently queued pairs are counted immediately; score messages are
    posted afterward. Flips/embeds that arrive while posting stay queued
    and are counted on the next pass — no history lookups.
    """
    state = form.get("game_state") or {}
    if state.get("game_type") != "coinflip":
        return
    if state.get("cf_draining"):
        return
    state["cf_draining"] = True
    state["scoring"] = True
    try:
        while form.get("game_state") is state:
            scored_lines = []
            game_over = False
            while True:
                pair = _take_cf_pair(state)
                if pair is None:
                    break
                _cmd_id, flip = pair
                user_side = (state.get("user_side") or "heads").lower()
                if flip == user_side:
                    state["adder_score"] += 1
                else:
                    state["self_score"] += 1
                scored_lines.append(f"`{state['self_score']}-{state['adder_score']}`")
                first_to = int(state.get("first_to") or 2)
                if state["self_score"] >= first_to or state["adder_score"] >= first_to:
                    game_over = True
                    break

            if not scored_lines:
                break

            ticket_channel = channel
            if bot and form.get("ticket_channel_id") and getattr(channel, "id", None) != form["ticket_channel_id"]:
                ticket_channel = await get_ticket_channel(bot, form, fallback=channel)
            for line in scored_lines:
                await send_channel(ticket_channel, line)

            if game_over:
                if form.get("match_settled"):
                    return
                self_won = state["self_score"] >= int(state.get("first_to") or 2)
                await end_game(ticket_channel, form, self_won, bot_user, bot)
                return
    finally:
        if form.get("game_state") is state:
            state["cf_draining"] = False
            state["scoring"] = False
            state["waiting_for_embed"] = True


async def handle_da_hood_message(message, form, bot_user, bot):
    state = form["game_state"]
    if state.get("game_type") == "coinflip":
        await handle_coinflip_embed(message, form, bot_user, bot)
    else:
        await handle_roll_embed(message, form, bot_user, bot)


async def start_game(channel, form, bot_user, bot=None):
    from users import (
        credit_rakeback,
        debit_rakeback_stake_for_form,
        record_user_wager_on_game_start,
    )
    from message_queue import send_channel

    if not form.get("player_confirmed"):
        print(f"[start_game] blocked — player has not confirmed in #{getattr(channel, 'name', channel.id)}")
        form["waiting_for_adder_confirm"] = True
        form["waiting_for_confirm"] = False
        return
    form.pop("player_confirmed", None)
    form.pop("match_settled", None)
    form.pop("winnings_recorded", None)
    form.pop("settled_bets", None)
    form.pop("settle_ledger", None)
    form.pop("match_house_bankroll_usd", None)
    form.pop("hold_stake_deducted", None)
    # Keep match_fair_edge from funding for this match; otherwise allow a fresh edge.
    if form.get("pending_wager_usd") is None and form.get("pending_hold_deduct") is None:
        form.pop("match_fair_edge", None)

    # Debit rakeback before hold; refund if hold apply fails.
    ok, err, rb_debited = await debit_rakeback_stake_for_form(form)
    if not ok:
        await send_channel(channel, err or "❌ Could not apply rakeback.")
        await payout_winnings_if_any(channel, form)
        return

    needs_hold = form.pop("pending_rerun_fund", False) or form.get("pending_hold_deduct") is not None
    if needs_hold or form.get("pending_wager_usd") is not None:
        if not await apply_hold_after_confirm(channel, form):
            if rb_debited > 0 and form.get("ticket_user_id"):
                await credit_rakeback(form["ticket_user_id"], rb_debited)
            await payout_winnings_if_any(channel, form)
            return
    else:
        # No hold apply path (e.g. testing) — still freeze stakes for settlement.
        from postgame import lock_settled_bets
        lock_settled_bets(form)

    from bets import apply_player_hold_stake
    apply_player_hold_stake(form)

    # Investor shares use the locked pool bankroll at settle time (not a per-game
    # freeze) so concurrent tickets serialize correctly.
    form.pop("match_house_bankroll_usd", None)

    save_session_from_form(channel.id, form)

    await record_user_wager_on_game_start(form)
    form["game_started"] = True
    form["ticket_channel_id"] = channel.id
    save_session_from_form(channel.id, form)
    if bot:
        asyncio.create_task(notify_admin_game_started(bot, channel, form))
    responses = form["responses"]
    game = responses.get("game", "dice")

    if game == "coinflip":
        side = (responses.get("side", "heads") or "heads").lower()
        if side in ("h", "heads"):
            user_side, house_side = "heads", "tails"
        elif side in ("t", "tails"):
            user_side, house_side = "tails", "heads"
        else:
            user_side, house_side = side, "tails" if side == "heads" else "heads"

        gamemode = responses.get("gamemode", "lead")
        if gamemode == "lead_10":
            gamemode = "lead"
            first_to_raw = responses.get("first_to") or "ft2"
        else:
            first_to_raw = responses.get("first_to", "ft3")
        first_to = int(str(first_to_raw).replace("ft", "") or "3")
        is_lead = gamemode == "lead"
        self_score, adder_score = (1, 0) if is_lead else (0, 0)

        form["game_state"] = {
            "game_type": "coinflip",
            "gamemode": gamemode,
            "first_to": first_to,
            "user_side": user_side,
            "house_side": house_side,
            "self_score": self_score,
            "adder_score": adder_score,
            "waiting_for_embed": True,
            "scoring": False,
            "cf_draining": False,
            "consumed_embed_ids": set(),
            "consumed_cf_cmd_ids": set(),
            "pending_cf_cmd_ids": [],
            "queued_cf_embeds": [],
        }
        if is_lead:
            await send_channel(channel, f"`{self_score}-{adder_score}`")
        return

    first_to = int(responses.get("first_to", "ft3").replace("ft", ""))
    first_raw = responses.get("first", "@gengardicer 1").replace(" 1", "").strip()
    ticket_user_id = form.get("ticket_user_id")
    if first_raw in ("@mention", "you") or (
        ticket_user_id and str(ticket_user_id) in first_raw
    ):
        first_player = "you"
    elif first_raw in ("@gengardicer", "me") or str(bot_user.id) in first_raw:
        first_player = "me"
    else:
        first_player = first_raw
    gamemode = responses.get("gamemode", "fair")
    if gamemode == "lead_10":
        gamemode = "lead"
    is_lead = gamemode == "lead"
    self_score, adder_score = (1, 0) if is_lead else (0, 0)
    # Ignore any -roll / embed pairing at or before this watermark (pre-confirm noise).
    roll_floor_id = await _channel_latest_message_id(channel)
    form["game_state"] = {
        "game_type": "dice",
        "first_to": first_to,
        "mode": responses.get("mode", "normal"),
        "gamemode": gamemode,
        "self_score": self_score,
        "adder_score": adder_score,
        "first_player": first_player,
        "current_player": first_player,
        "waiting_for_embed": False,
        "roll_initiator_id": None,
        "user_totals_queue": [],
        "pending_bot_total": None,
        "awaiting_user_after_bot": False,
        "bot_first_embed_id": None,
        "consumed_embed_ids": set(),
        "pending_user_embeds": 0,
        "pending_roll_message_ids": [],
        "queued_user_roll_ids": [],
        "prefetched_user_totals": [],
        "consumed_roll_cmd_ids": set(),
        "bot_rolls_remaining": 0,
        "bot_roll_in_flight": False,
        "pending_bot_roll_cmd_id": None,
        "scoring": False,
        "roll_cmd_floor_id": roll_floor_id,
    }
    if is_lead:
        await send_channel(channel, f"`{self_score}-{adder_score}`")
    roll_channel = await get_ticket_channel(bot, form) if bot else channel
    await do_next_roll(roll_channel, form, bot_user, bot)
