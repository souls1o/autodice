import config
from message_queue import send_channel

active_forms = {}
ticket_channels = set()
ticket_sessions = {}
maintenance_mode = False
maintenance_notified_channels = set()
_auto_post_channel_id = None
_auto_post_channel_manual = False


def get_auto_post_channel_id():
    if _auto_post_channel_id is not None:
        return _auto_post_channel_id
    return config.AUTO_POST_CHANNEL_ID


def is_auto_post_channel_manual():
    return _auto_post_channel_manual


def set_auto_post_channel_id(channel_id, *, manual=False):
    global _auto_post_channel_id, _auto_post_channel_manual
    old_id = get_auto_post_channel_id()
    _auto_post_channel_id = channel_id
    if manual:
        _auto_post_channel_manual = True
    if old_id in config.CHANNEL_BLACKLIST and old_id != channel_id:
        config.CHANNEL_BLACKLIST.remove(old_id)
    if channel_id not in config.CHANNEL_BLACKLIST:
        config.CHANNEL_BLACKLIST.append(channel_id)


def clear_auto_post_channel_override():
    global _auto_post_channel_id, _auto_post_channel_manual
    _auto_post_channel_id = None
    _auto_post_channel_manual = False


def is_maintenance_mode():
    return maintenance_mode


def toggle_maintenance():
    global maintenance_mode
    maintenance_mode = not maintenance_mode
    if not maintenance_mode:
        maintenance_notified_channels.clear()
    return maintenance_mode


async def notify_maintenance(channel):
    if channel.id in maintenance_notified_channels:
        return
    maintenance_notified_channels.add(channel.id)
    try:
        await send_channel(channel, "🚧 **MAINTENANCE MODE IS ENABLED** 🚧")
    except Exception:
        maintenance_notified_channels.discard(channel.id)


def register_ticket_channel(channel_id):
    if channel_id in ticket_channels:
        return False
    ticket_channels.add(channel_id)
    return True


def unregister_ticket_channel(channel_id):
    ticket_channels.discard(channel_id)


def get_ticket_session(channel_id):
    return ticket_sessions.setdefault(channel_id, {
        "ticket_user_id": None,
        "winnings_usd": 0.0,
        "winnings_crypto": 0.0,
        "winnings_coin": "ltc",
    })


def save_session_from_form(channel_id, form):
    if not form:
        return
    session = get_ticket_session(channel_id)
    if form.get("ticket_user_id"):
        session["ticket_user_id"] = form["ticket_user_id"]
    session["winnings_usd"] = form.get("winnings_usd", 0.0)
    session["winnings_crypto"] = form.get("winnings_crypto", 0.0)
    session["self_hold_usd"] = form.get("self_hold_usd", session["winnings_usd"])
    session["player_hold_usd"] = form.get("player_hold_usd", 0.0)
    session["winnings_coin"] = form.get("winnings_coin", session.get("winnings_coin", "ltc"))
    session["total_wagered_usd"] = form.get("total_wagered_usd", 0.0)
    if form.get("games_played") is not None:
        session["games_played"] = form.get("games_played")
    if form.get("player_wagered_usd") is not None:
        session["player_wagered_usd"] = form.get("player_wagered_usd")
    if form.get("bot_wagered_usd") is not None:
        session["bot_wagered_usd"] = form.get("bot_wagered_usd")
    if form.get("ticket_profit_usd") is not None:
        session["ticket_profit_usd"] = form.get("ticket_profit_usd")
    if form.get("funds_recipient_id"):
        session["funds_recipient_id"] = form["funds_recipient_id"]
    if form.get("game_confirmer_user_id"):
        session["game_confirmer_user_id"] = form["game_confirmer_user_id"]
    if "vouch_confirmer_id" in form:
        if form.get("vouch_confirmer_id"):
            session["vouch_confirmer_id"] = form["vouch_confirmer_id"]
        else:
            session.pop("vouch_confirmer_id", None)
    if "vouch_games" in form:
        try:
            vg = int(form.get("vouch_games") or 0)
        except (TypeError, ValueError):
            vg = 0
        if vg > 0:
            session["vouch_games"] = vg
        else:
            session.pop("vouch_games", None)
    if form.get("payout_address"):
        session["payout_address"] = form["payout_address"]
    if form.get("house_deposit_addresses"):
        session["house_deposit_addresses"] = dict(form["house_deposit_addresses"])
    if form.get("rakeback_bet"):
        session["rakeback_bet"] = True
        session["rakeback_stake"] = form.get("rakeback_stake")
    else:
        session.pop("rakeback_bet", None)
        session.pop("rakeback_stake", None)
    if form.get("responses"):
        session["responses"] = dict(form["responses"])
    if form.get("last_completed_responses"):
        session["last_completed_responses"] = dict(form["last_completed_responses"])
    if form.get("game_started"):
        session["game_started"] = True
    if form.get("settled_bets"):
        session["settled_bets"] = dict(form["settled_bets"])
    if form.get("match_fair_edge") is not None:
        session["match_fair_edge"] = form["match_fair_edge"]
    if form.get("match_house_bankroll_usd") is not None:
        session["match_house_bankroll_usd"] = form["match_house_bankroll_usd"]
    if form.get("hold_stake_deducted") is not None:
        session["hold_stake_deducted"] = form["hold_stake_deducted"]
    if form.get("stake_from_hold") is not None:
        session["stake_from_hold"] = bool(form["stake_from_hold"])
    if form.get("player_stake_from_hold") is not None:
        session["player_stake_from_hold"] = form["player_stake_from_hold"]


def form_from_session(channel_id):
    """Rebuild an active form from the persisted ticket session (e.g. after 'no')."""
    session = ticket_sessions.get(channel_id)
    if not session or not session.get("ticket_user_id"):
        return None
    form = new_form_dict(channel_id, session.get("ticket_user_id"))
    # Prefer last completed match rules for !rerun.
    completed = session.get("last_completed_responses")
    if completed:
        form["responses"] = dict(completed)
        form["last_completed_responses"] = dict(completed)
    elif session.get("responses"):
        form["responses"] = dict(session["responses"])
    if session.get("payout_address"):
        form["payout_address"] = session["payout_address"]
    if session.get("funds_recipient_id"):
        form["funds_recipient_id"] = session["funds_recipient_id"]
    if session.get("rakeback_bet"):
        form["rakeback_bet"] = True
        form["rakeback_stake"] = session.get("rakeback_stake")
    form["total_wagered_usd"] = session.get("total_wagered_usd", 0.0)
    return form


def is_game_in_progress(form):
    """True after both self and player confirmed (active match)."""
    return bool(form and form.get("game_state"))


def can_cancel_ticket(channel_id, form=None):
    form = form or active_forms.get(channel_id)
    if form and (form.get("game_started") or form.get("game_state")):
        return False
    session = ticket_sessions.get(channel_id, {})
    if session.get("game_started"):
        return False
    return True


def apply_session_to_form(channel_id, form):
    session = get_ticket_session(channel_id)
    if session.get("ticket_user_id"):
        form["ticket_user_id"] = session["ticket_user_id"]
    form["winnings_usd"] = session.get("winnings_usd", 0.0)
    form["winnings_crypto"] = session.get("winnings_crypto", 0.0)
    form["self_hold_usd"] = session.get("self_hold_usd", session.get("winnings_usd", 0.0))
    form["player_hold_usd"] = session.get("player_hold_usd", 0.0)
    form["winnings_coin"] = session.get("winnings_coin", "ltc")
    form["game_confirmer_user_id"] = session.get("game_confirmer_user_id")
    if session.get("vouch_confirmer_id"):
        form["vouch_confirmer_id"] = session["vouch_confirmer_id"]
        form["vouch_games"] = int(session.get("vouch_games") or 0)
    if session.get("payout_address") and not form.get("payout_address"):
        form["payout_address"] = session["payout_address"]
    if session.get("house_deposit_addresses"):
        existing = dict(form.get("house_deposit_addresses") or {})
        existing.update(session["house_deposit_addresses"])
        form["house_deposit_addresses"] = existing
    if session.get("rakeback_bet"):
        form["rakeback_bet"] = True
        if session.get("rakeback_stake") is not None:
            form["rakeback_stake"] = session["rakeback_stake"]
    if session.get("responses") and not form.get("responses"):
        form["responses"] = dict(session["responses"])
    form["total_wagered_usd"] = session.get("total_wagered_usd", form.get("total_wagered_usd", 0.0))


def get_hold_data(channel_id):
    from bets import get_player_hold_usd, get_self_hold_usd, sync_legacy_winnings, sync_winnings_crypto

    form = active_forms.get(channel_id)
    if form:
        sync_legacy_winnings(form)
        sync_winnings_crypto(form)
        save_session_from_form(channel_id, form)
        return (
            get_self_hold_usd(form),
            get_player_hold_usd(form),
            form.get("winnings_coin", "ltc"),
        )
    session = ticket_sessions.get(channel_id) or {}
    return (
        get_self_hold_usd(session),
        get_player_hold_usd(session),
        session.get("winnings_coin", "ltc"),
    )


def new_form_dict(channel_id, ticket_user_id):
    session = get_ticket_session(channel_id)
    if ticket_user_id:
        session["ticket_user_id"] = ticket_user_id
    form = {
        "ticket_user_id": ticket_user_id or session.get("ticket_user_id"),
        "step": 0,
        "responses": {},
        "waiting_for_address": False,
        "waiting_for_confirm": False,
        "winnings_usd": session.get("winnings_usd", 0.0),
        "winnings_crypto": session.get("winnings_crypto", 0.0),
        "self_hold_usd": session.get("self_hold_usd", session.get("winnings_usd", 0.0)),
        "player_hold_usd": session.get("player_hold_usd", 0.0),
        "winnings_coin": session.get("winnings_coin", "ltc"),
        "game_confirmer_user_id": session.get("game_confirmer_user_id"),
        "total_wagered_usd": session.get("total_wagered_usd", 0.0),
    }
    if session.get("vouch_confirmer_id"):
        form["vouch_confirmer_id"] = session["vouch_confirmer_id"]
        form["vouch_games"] = int(session.get("vouch_games") or 0)
    if session.get("payout_address"):
        form["payout_address"] = session["payout_address"]
    if session.get("house_deposit_addresses"):
        form["house_deposit_addresses"] = dict(session["house_deposit_addresses"])
    if session.get("funds_recipient_id"):
        form["funds_recipient_id"] = session["funds_recipient_id"]
    if session.get("rakeback_bet"):
        form["rakeback_bet"] = True
        form["rakeback_stake"] = session.get("rakeback_stake")
    return form


def is_ticket_channel(channel):
    if channel.id in ticket_channels or channel.id in active_forms or channel.id in ticket_sessions:
        return True
    return "ticket" in channel.name.lower()


def get_form(channel_id):
    return active_forms.get(channel_id)


def cancel_rerun_timeout(form):
    if not form:
        return
    task = form.pop("rerun_timeout_task", None)
    if task and not task.done():
        task.cancel()


def cancel_active_form(channel, form=None):
    cancel_rerun_timeout(form)
    if form:
        save_session_from_form(channel.id, form)
    active_forms.pop(channel.id, None)


def clear_ticket_session(channel_id):
    cancel_rerun_timeout(active_forms.get(channel_id))
    active_forms.pop(channel_id, None)
    ticket_sessions.pop(channel_id, None)
    ticket_channels.discard(channel_id)


def finish_form(channel, form, *, payout=False):
    """End the active form. Hold/winnings are never cleared here — only channel delete is."""
    cancel_rerun_timeout(form)
    session = get_ticket_session(channel.id)
    # After a played game (or payout), require a bot ping / !rerun to start again.
    if form.get("game_started") or session.get("game_started"):
        session["game_started"] = True
        session["require_bot_ping"] = True
    save_session_from_form(channel.id, form)
    active_forms.pop(channel.id, None)
