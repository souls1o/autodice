"""House investor stakes: whitelist, LTC deposits, proportional game P/L, withdraw."""

from datetime import datetime

from services import db

investors_collection = db.investors
investor_ledger_collection = db.investor_ledger

# address -> {user_id, coin, last_balance, seen_receipt_ids}
_tracked_investor_addresses = {}


def _uid(discord_id):
    return str(int(discord_id))


def _fmt_money(value):
    return f"${float(value):,.2f}"


async def get_investor(discord_id):
    try:
        uid = int(discord_id)
    except (TypeError, ValueError):
        return None
    return await investors_collection.find_one({"_id": _uid(uid)})


async def is_active_investor(discord_id):
    doc = await get_investor(discord_id)
    return bool(doc and doc.get("active"))


async def list_active_investors():
    cursor = investors_collection.find({"active": True})
    return await cursor.to_list(None)


async def add_investor(discord_id):
    """Whitelist an investor. Returns (ok, message)."""
    try:
        uid = int(discord_id)
    except (TypeError, ValueError):
        return False, "❌ Invalid user id."
    now = datetime.utcnow()
    existing = await get_investor(uid)
    if existing and existing.get("active"):
        return True, f"✅ <@{uid}> is already an investor."
    if existing:
        await investors_collection.update_one(
            {"_id": _uid(uid)},
            {
                "$set": {
                    "active": True,
                    "updated_at": now,
                    "discord_id": uid,
                }
            },
        )
        return True, f"✅ Re-activated investor <@{uid}>."
    await investors_collection.insert_one({
        "_id": _uid(uid),
        "discord_id": uid,
        "stake_usd": 0.0,
        "deposit_address": None,
        "active": True,
        "created_at": now,
        "updated_at": now,
    })
    return True, f"✅ Added investor <@{uid}> (`{uid}`).\nThey can DM `!invest` for a deposit address."


async def remove_investor(discord_id):
    """Deactivate an investor (keeps stake history). Returns (ok, message)."""
    try:
        uid = int(discord_id)
    except (TypeError, ValueError):
        return False, "❌ Invalid user id."
    doc = await get_investor(uid)
    if not doc or not doc.get("active"):
        return False, f"❌ <@{uid}> is not an active investor."
    await investors_collection.update_one(
        {"_id": _uid(uid)},
        {"$set": {"active": False, "updated_at": datetime.utcnow()}},
    )
    stake = round(float(doc.get("stake_usd", 0) or 0), 2)
    return True, (
        f"✅ Removed investor <@{uid}>. "
        f"Stake remains {_fmt_money(stake)} (inactive — no further P/L)."
    )


async def build_investors_list_text():
    from services import get_house_balance_usd

    investors = await list_active_investors()
    house_usd = await get_house_balance_usd()
    if not investors:
        return (
            f"**🏦 Investors**\n"
            f"House: `{_fmt_money(house_usd)}`\n"
            f"_No active investors._"
        )
    lines = [
        f"**🏦 Investors** — House `{_fmt_money(house_usd)}`",
        "",
    ]
    total_stake = 0.0
    ranked = sorted(
        investors,
        key=lambda d: float(d.get("stake_usd", 0) or 0),
        reverse=True,
    )
    for doc in ranked:
        uid = int(doc.get("discord_id") or doc["_id"])
        stake = round(float(doc.get("stake_usd", 0) or 0), 2)
        total_stake += stake
        pct = (stake / house_usd * 100.0) if house_usd > 0 else 0.0
        lines.append(
            f"• <@{uid}> — `{_fmt_money(stake)}` ({pct:.1f}%)"
        )
    lines.append("")
    lines.append(f"**Total investor stake:** `{_fmt_money(total_stake)}`")
    return "\n".join(lines)


def track_investor_deposit_address(user_id, address, coin="ltc"):
    if not address:
        return
    key = str(address).strip()
    existing = _tracked_investor_addresses.get(key)
    if existing and int(existing.get("user_id") or 0) == int(user_id):
        return
    _tracked_investor_addresses[key] = {
        "user_id": int(user_id),
        "coin": (coin or "ltc").lower(),
        "last_balance": None,
        "seen_receipt_ids": None,
    }


async def ensure_investor_deposit_address(discord_id):
    """
    Create/reuse personal LTC deposit address for an active investor.
    Returns (ok, message_or_address_text).
    """
    from services import create_apirone_address

    doc = await get_investor(discord_id)
    if not doc or not doc.get("active"):
        return False, "❌ You are not an active investor. Ask admin to `!addinvestor` you."

    uid = int(doc.get("discord_id") or discord_id)
    address = (doc.get("deposit_address") or "").strip() or None
    if not address:
        address = await create_apirone_address("ltc")
        if not address:
            return False, "❌ Failed to generate LTC deposit address. Try again later."
        await investors_collection.update_one(
            {"_id": _uid(uid)},
            {
                "$set": {
                    "deposit_address": address,
                    "updated_at": datetime.utcnow(),
                }
            },
        )
    track_investor_deposit_address(uid, address, "ltc")
    stake = round(float(doc.get("stake_usd", 0) or 0), 2)
    return True, "\n".join([
        "**📈 Investor deposit**",
        f"Send **LTC** to: `{address}`",
        f"**Current stake:** `{_fmt_money(stake)}`",
        "Deposits credit your stake automatically.",
        "Withdraw: `!withdraw <usd|all> <ltc_address>`",
    ])


async def credit_investor_deposit(user_id, usd, *, coin_amount=None, coin="ltc", address=None):
    """Credit stake from an inbound LTC deposit. Returns new stake or 0."""
    usd = round(float(usd or 0), 2)
    if usd <= 0:
        return 0.0
    uid = int(user_id)
    doc = await get_investor(uid)
    if not doc or not doc.get("active"):
        print(f"[investor] deposit ignored — {uid} not active")
        return 0.0
    result = await investors_collection.find_one_and_update(
        {"_id": _uid(uid), "active": True},
        {
            "$inc": {"stake_usd": usd},
            "$set": {"updated_at": datetime.utcnow()},
        },
        return_document=True,
    )
    if not result:
        return 0.0
    stake = round(float(result.get("stake_usd", 0) or 0), 2)
    await investors_collection.update_one(
        {"_id": _uid(uid)},
        {"$set": {"stake_usd": stake}},
    )
    await investor_ledger_collection.insert_one({
        "user_id": uid,
        "type": "deposit",
        "amount": usd,
        "stake_after": stake,
        "coin": coin,
        "coin_amount": coin_amount,
        "address": address,
        "created_at": datetime.utcnow(),
    })
    print(f"[investor] deposit user={uid} +${usd} → stake=${stake}")
    return stake


async def hydrate_investor_deposit_trackers():
    """Load active investor deposit addresses into the in-memory poller map."""
    cursor = investors_collection.find({
        "active": True,
        "deposit_address": {"$nin": [None, ""]},
    })
    async for doc in cursor:
        addr = (doc.get("deposit_address") or "").strip()
        if not addr:
            continue
        uid = int(doc.get("discord_id") or doc["_id"])
        track_investor_deposit_address(uid, addr, "ltc")


def house_pnl_from_match(self_won, his_bet_usd, my_bet_usd, rakeback):
    """Same house P/L convention as track_stats."""
    if rakeback:
        return 0.0 if self_won else round(-float(my_bet_usd or 0), 2)
    return round(
        float(his_bet_usd or 0) if self_won else -float(my_bet_usd or 0),
        2,
    )


async def apply_investor_pnl(self_won, form):
    """
    Split house P/L across active investors by stake / house_balance.
    Called once per settled game from _flush_settle_ledger.
    """
    from bets import get_match_bets
    from services import get_house_balance_usd

    his_bet_usd, my_bet_usd, _coin, rakeback = get_match_bets(form)
    house_pnl = house_pnl_from_match(self_won, his_bet_usd, my_bet_usd, rakeback)
    if house_pnl == 0:
        return

    house_usd = await get_house_balance_usd()
    if house_usd <= 0:
        print(f"[investor] skip PnL — house_usd={house_usd}")
        return

    investors = await list_active_investors()
    if not investors:
        return

    channel_id = form.get("ticket_channel_id")
    for doc in investors:
        stake = round(float(doc.get("stake_usd", 0) or 0), 2)
        if stake <= 0:
            continue
        uid = int(doc.get("discord_id") or doc["_id"])
        share = stake / house_usd
        delta = round(house_pnl * share, 2)
        if delta == 0:
            continue
        new_stake = max(0.0, round(stake + delta, 2))
        await investors_collection.update_one(
            {"_id": _uid(uid)},
            {
                "$set": {
                    "stake_usd": new_stake,
                    "updated_at": datetime.utcnow(),
                }
            },
        )
        await investor_ledger_collection.insert_one({
            "user_id": uid,
            "type": "pnl",
            "amount": delta,
            "stake_before": stake,
            "stake_after": new_stake,
            "house_pnl": house_pnl,
            "house_usd": house_usd,
            "share": round(share, 6),
            "self_won": bool(self_won),
            "channel_id": int(channel_id) if channel_id else None,
            "created_at": datetime.utcnow(),
        })
        print(
            f"[investor] pnl user={uid} delta={delta:+.2f} "
            f"stake {stake:.2f}->{new_stake:.2f} "
            f"share={share:.4f} house_pnl={house_pnl:+.2f}"
        )


async def investor_withdraw(discord_id, usd_amount, ltc_address):
    """
    Deduct stake then send LTC from house wallet. Refunds stake if transfer fails.
    Returns (ok, message).
    """
    address = (ltc_address or "").strip()
    if not address:
        return False, "❌ Missing LTC address."

    doc = await get_investor(discord_id)
    if not doc or not doc.get("active"):
        return False, "❌ You are not an active investor."

    uid = int(doc.get("discord_id") or discord_id)
    balance = round(float(doc.get("stake_usd", 0) or 0), 2)

    raw = str(usd_amount or "").strip().lower()
    if raw == "all":
        usd = balance
    else:
        try:
            usd = round(float(usd_amount), 2)
        except (TypeError, ValueError):
            return False, "❌ Amount must be a number or `all`."
    if usd <= 0:
        if raw == "all":
            return False, "❌ Stake is `$0.00` — nothing to withdraw."
        return False, "❌ Amount must be greater than 0."
    if balance < usd:
        return False, f"❌ Insufficient stake (`{_fmt_money(balance)}` available)."

    result = await investors_collection.find_one_and_update(
        {"_id": _uid(uid), "active": True, "stake_usd": {"$gte": usd}},
        {
            "$inc": {"stake_usd": -usd},
            "$set": {"updated_at": datetime.utcnow()},
        },
        return_document=True,
    )
    if not result:
        return False, "❌ Insufficient stake."

    remaining = round(float(result.get("stake_usd", 0) or 0), 2)
    await investors_collection.update_one(
        {"_id": _uid(uid)},
        {"$set": {"stake_usd": remaining}},
    )

    from services import admin_withdraw_usd

    ok, msg = await admin_withdraw_usd("ltc", address, usd)
    if not ok:
        refunded = await investors_collection.find_one_and_update(
            {"_id": _uid(uid)},
            {
                "$inc": {"stake_usd": usd},
                "$set": {"updated_at": datetime.utcnow()},
            },
            return_document=True,
        )
        restored = round(float((refunded or {}).get("stake_usd", balance) or balance), 2)
        await investors_collection.update_one(
            {"_id": _uid(uid)},
            {"$set": {"stake_usd": restored}},
        )
        await investor_ledger_collection.insert_one({
            "user_id": uid,
            "type": "withdraw_failed_refund",
            "amount": usd,
            "stake_after": restored,
            "address": address,
            "error": msg,
            "created_at": datetime.utcnow(),
        })
        return False, msg

    await investor_ledger_collection.insert_one({
        "user_id": uid,
        "type": "withdraw",
        "amount": -usd,
        "stake_after": remaining,
        "address": address,
        "created_at": datetime.utcnow(),
    })
    return True, (
        f"✅ Withdrew **{_fmt_money(usd)}** LTC to `{address}`\n"
        f"**Remaining stake:** `{_fmt_money(remaining)}`"
    )
