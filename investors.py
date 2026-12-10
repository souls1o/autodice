"""House investor stakes: whitelist, LTC deposits, proportional game P/L, withdraw."""

import asyncio
from datetime import datetime

from services import db

investors_collection = db.investors
investor_ledger_collection = db.investor_ledger
investor_meta_collection = db.investor_meta

HOUSE_META_ID = "house"

# Serializes deposits / withdraws / game PnL so concurrent tickets can't race shares.
_investor_lock = asyncio.Lock()

# address -> {user_id, coin, last_balance, seen_receipt_ids}
_tracked_investor_addresses = {}

# Dedicated house top-up address (pool only — no investor stake).
# address -> {coin, last_balance, seen_receipt_ids}
_tracked_house_deposit_addresses = {}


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


async def get_pool_bankroll(*, init_from_apirone=True):
    """
    Accounting house bankroll for investor ownership %.
    Moves with deposits, withdraws, and game PnL under _investor_lock.
    """
    doc = await investor_meta_collection.find_one({"_id": HOUSE_META_ID})
    if doc and doc.get("bankroll_usd") is not None:
        try:
            val = round(float(doc["bankroll_usd"]), 2)
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    if not init_from_apirone:
        return 0.0
    from services import get_house_balance_usd

    bankroll = await get_house_balance_usd(fresh=True)
    bankroll = round(float(bankroll or 0), 2)
    await investor_meta_collection.update_one(
        {"_id": HOUSE_META_ID},
        {
            "$set": {
                "bankroll_usd": bankroll,
                "updated_at": datetime.utcnow(),
                "source": "apirone_init",
            }
        },
        upsert=True,
    )
    print(f"[investor] pool bankroll initialized from Apirone ${bankroll:.2f}")
    return bankroll


async def set_pool_bankroll(bankroll_usd, *, source="manual"):
    bankroll = max(0.0, round(float(bankroll_usd or 0), 2))
    await investor_meta_collection.update_one(
        {"_id": HOUSE_META_ID},
        {
            "$set": {
                "bankroll_usd": bankroll,
                "updated_at": datetime.utcnow(),
                "source": source,
            }
        },
        upsert=True,
    )
    return bankroll


async def adjust_pool_bankroll(delta_usd, *, source="adjust"):
    """Add delta to pool bankroll (can go no lower than 0). Returns new bankroll."""
    current = await get_pool_bankroll(init_from_apirone=True)
    return await set_pool_bankroll(current + float(delta_usd or 0), source=source)


# Ignore tiny LTC price noise; still catch meaningful moves.
_LTC_MARK_MIN_RATIO_DELTA = 0.001  # 0.1%


async def _mark_stakes_to_ltc_price_unlocked():
    """
    Scale pool + all investor stakes by LTC USD price change.
    Ownership % stays the same; USD balances move with Litecoin.
    Caller must hold _investor_lock.
    Returns (scaled, old_price, new_price, ratio) or (False, None, None, None).
    """
    from bets import get_price_async

    try:
        price = float(await get_price_async("ltc"))
    except Exception as exc:
        print(f"[investor] LTC price mark failed: {exc}")
        return False, None, None, None
    if price <= 0:
        return False, None, None, None

    doc = await investor_meta_collection.find_one({"_id": HOUSE_META_ID}) or {}
    try:
        marked = float(doc["ltc_mark_price"]) if doc.get("ltc_mark_price") is not None else None
    except (TypeError, ValueError):
        marked = None

    if marked is None or marked <= 0:
        await investor_meta_collection.update_one(
            {"_id": HOUSE_META_ID},
            {
                "$set": {
                    "ltc_mark_price": price,
                    "updated_at": datetime.utcnow(),
                }
            },
            upsert=True,
        )
        print(f"[investor] LTC mark price seeded @ ${price:.4f}")
        return False, None, price, None

    ratio = price / marked
    if abs(ratio - 1.0) < _LTC_MARK_MIN_RATIO_DELTA:
        return False, marked, price, ratio

    bankroll = await get_pool_bankroll(init_from_apirone=True)
    new_bankroll = await set_pool_bankroll(bankroll * ratio, source="ltc_price")
    await investor_meta_collection.update_one(
        {"_id": HOUSE_META_ID},
        {
            "$set": {
                "ltc_mark_price": price,
                "updated_at": datetime.utcnow(),
            }
        },
        upsert=True,
    )

    now = datetime.utcnow()
    cursor = investors_collection.find({"stake_usd": {"$gt": 0}})
    async for inv in cursor:
        uid = int(inv.get("discord_id") or inv["_id"])
        before = round(float(inv.get("stake_usd", 0) or 0), 2)
        after = max(0.0, round(before * ratio, 2))
        if after == before:
            continue
        await investors_collection.update_one(
            {"_id": _uid(uid)},
            {"$set": {"stake_usd": after, "updated_at": now}},
        )
        await investor_ledger_collection.insert_one({
            "user_id": uid,
            "type": "ltc_price",
            "amount": round(after - before, 2),
            "stake_before": before,
            "stake_after": after,
            "price_before": marked,
            "price_after": price,
            "ratio": round(ratio, 8),
            "bankroll_after": new_bankroll,
            "created_at": now,
        })
        print(
            f"[investor] LTC mark user={uid} "
            f"${before:.2f}->${after:.2f} "
            f"ltc ${marked:.4f}->${price:.4f} ({ratio:.4%})"
        )

    print(
        f"[investor] LTC mark pool ${bankroll:.2f}->${new_bankroll:.2f} "
        f"ltc ${marked:.4f}->${price:.4f}"
    )
    return True, marked, price, ratio


async def mark_investor_stakes_to_ltc_price():
    """Public wrapper: mark stakes/pool to live LTC USD under the global lock."""
    async with _investor_lock:
        return await _mark_stakes_to_ltc_price_unlocked()


async def sync_pool_bankroll_from_apirone():
    """Reset accounting bankroll to live Apirone house balance. Returns (ok, message)."""
    from services import get_house_balance_usd

    async with _investor_lock:
        # Price-mark first so stake/pool ratio stays coherent, then snap pool to wallet.
        await _mark_stakes_to_ltc_price_unlocked()
        bankroll = round(float(await get_house_balance_usd(fresh=True) or 0), 2)
        await set_pool_bankroll(bankroll, source="apirone_sync")
        return True, (
            f"✅ Investor pool bankroll synced to Apirone: `{_fmt_money(bankroll)}`"
        )


async def set_investor_stake(discord_id, stake_usd):
    """Admin: set absolute investor stake (fix bad PnL). Returns (ok, message)."""
    try:
        uid = int(discord_id)
        stake = round(float(stake_usd), 2)
    except (TypeError, ValueError):
        return False, "❌ Invalid user id or stake amount."
    if stake < 0:
        return False, "❌ Stake cannot be negative."

    async with _investor_lock:
        doc = await get_investor(uid)
        if not doc:
            return False, f"❌ <@{uid}> is not an investor. Use `!addinvestor` first."
        before = round(float(doc.get("stake_usd", 0) or 0), 2)
        await investors_collection.update_one(
            {"_id": _uid(uid)},
            {
                "$set": {
                    "stake_usd": stake,
                    "updated_at": datetime.utcnow(),
                    "active": True if doc.get("active", True) else False,
                }
            },
        )
        await investor_ledger_collection.insert_one({
            "user_id": uid,
            "type": "admin_set_stake",
            "amount": round(stake - before, 2),
            "stake_before": before,
            "stake_after": stake,
            "created_at": datetime.utcnow(),
        })
        bankroll = await get_pool_bankroll(init_from_apirone=True)
        pct = (stake / bankroll * 100.0) if bankroll > 0 else 0.0
        return True, (
            f"✅ Set <@{uid}> stake `{_fmt_money(before)}` → `{_fmt_money(stake)}` "
            f"({pct:.1f}% of pool `{_fmt_money(bankroll)}`)"
        )


def _ledger_pnl_batches(events):
    """
    Collapse multi-investor pnl rows from the same settlement into one game.

    Never merge two rows for the same user — consecutive games can share the
    same house_pnl / channel and would otherwise be under-counted.
    """
    batches = []
    i = 0
    n = len(events)
    while i < n:
        e = events[i]
        if e.get("type") != "pnl":
            batches.append(("single", e))
            i += 1
            continue
        try:
            house_pnl = round(float(e.get("house_pnl") or 0), 2)
        except (TypeError, ValueError):
            house_pnl = 0.0
        channel_id = e.get("channel_id")
        t0 = e.get("created_at") or datetime.utcnow()
        users = set()
        try:
            users.add(int(e.get("user_id")))
        except (TypeError, ValueError):
            pass
        j = i + 1
        while j < n:
            nxt = events[j]
            if nxt.get("type") != "pnl":
                break
            try:
                nxt_pnl = round(float(nxt.get("house_pnl") or 0), 2)
            except (TypeError, ValueError):
                break
            if nxt_pnl != house_pnl:
                break
            if channel_id is not None and nxt.get("channel_id") != channel_id:
                break
            try:
                nxt_uid = int(nxt.get("user_id"))
            except (TypeError, ValueError):
                break
            # Same user => different game (or duplicate), do not merge.
            if nxt_uid in users:
                break
            t1 = nxt.get("created_at") or t0
            try:
                if abs((t1 - t0).total_seconds()) > 30:
                    break
            except Exception:
                break
            users.add(nxt_uid)
            j += 1
        batches.append(("pnl", house_pnl, events[i:j]))
        i = j
    return batches


def _infer_starting_bankroll_from_first_game(replay_events, first_funding_amount):
    """
    Infer house bankroll immediately before the anchor deposit using the first
    post-deposit game's recorded house_usd and house_pnl.

    Even when house_usd was the buggy post-result Apirone balance:
      pre_result ≈ house_usd - house_pnl
      B0 ≈ pre_result - deposits_before_that_game
    """
    deposits_before_game = 0.0
    for event in replay_events:
        if event.get("type") == "deposit":
            try:
                deposits_before_game += round(float(event.get("amount") or 0), 2)
            except (TypeError, ValueError):
                pass
            continue
        if event.get("type") != "pnl":
            continue
        try:
            house_usd = float(event.get("house_usd"))
            house_pnl = float(event.get("house_pnl"))
        except (TypeError, ValueError):
            return None, "first game missing house_usd/house_pnl"
        if house_usd <= 0:
            return None, "first game house_usd invalid"
        pre_result = round(house_usd - house_pnl, 2)
        # deposits_before_game includes the anchor deposit and any tops-ups
        # before this first PnL.
        b0 = round(pre_result - deposits_before_game, 2)
        return b0, (
            f"first game reverse (pre `{_fmt_money(pre_result)}` − "
            f"deposits `{_fmt_money(deposits_before_game)}`)"
        )
    return None, "no post-deposit pnl found"


async def rebuild_investor_stakes_from_ledger(starting_bankroll=None):
    """
    Rebuild every investor stake by replaying deposits / withdraws / game PnL
    with correct share math (ignores historically wrong stake deltas).

    Replay is anchored at the first positive investor deposit so pre-investor
    house wins/losses do not distort later ownership math.

    If starting_bankroll is omitted, infer it from the first post-deposit game's
    recorded house balance (not live Apirone), so early losses cannot zero the
    pool and accidentally restart ownership at a later top-up.
    """
    from services import get_house_balance_usd

    async with _investor_lock:
        events = await investor_ledger_collection.find(
            {
                "type": {
                    "$in": [
                        "deposit",
                        "withdraw",
                        "pnl",
                        "house_deposit",
                        "house_withdraw",
                    ]
                }
            }
        ).sort([("created_at", 1), ("_id", 1)]).to_list(None)

        if not events:
            return False, "❌ No investor ledger events to replay."

        first_funding_idx = None
        first_funding_amount = 0.0
        for idx, event in enumerate(events):
            if event.get("type") != "deposit":
                continue
            try:
                amount = round(float(event.get("amount") or 0), 2)
            except (TypeError, ValueError):
                continue
            if amount > 0:
                first_funding_idx = idx
                first_funding_amount = amount
                break
        if first_funding_idx is None:
            return False, "❌ No positive investor deposit found in the ledger."

        replay_events = events[first_funding_idx:]
        replay_batches = _ledger_pnl_batches(replay_events)
        game_pnl_count = sum(1 for x in replay_batches if x[0] == "pnl")

        apirone = round(float(await get_house_balance_usd(fresh=True) or 0), 2)
        inferred = False
        infer_note = "manual"
        if starting_bankroll is None:
            starting_bankroll, infer_note = _infer_starting_bankroll_from_first_game(
                replay_events, first_funding_amount
            )
            if starting_bankroll is None:
                return False, (
                    f"❌ Could not infer starting bankroll ({infer_note}). "
                    f"Pass it explicitly: `!rebuildstakes <usd>`."
                )
            inferred = True
        else:
            starting_bankroll = round(float(starting_bankroll), 2)

        if starting_bankroll < 0:
            return False, (
                f"❌ Starting bankroll is negative (`{_fmt_money(starting_bankroll)}`). "
                f"Pass an explicit start: `!rebuildstakes <usd>`."
            )

        bankroll = float(starting_bankroll)
        stakes = {}
        wiped = False

        def _touch(uid):
            uid = int(uid)
            if uid not in stakes:
                stakes[uid] = 0.0
            return uid

        for item in replay_batches:
            if item[0] == "single":
                e = item[1]
                amt = round(float(e.get("amount") or 0), 2)
                if e.get("type") in ("house_deposit", "house_withdraw"):
                    # House capital in/out: pool only, no investor stake.
                    bankroll = max(0.0, round(bankroll + amt, 2))
                    continue
                uid = _touch(e.get("user_id"))
                if e.get("type") == "deposit":
                    stakes[uid] = round(stakes[uid] + amt, 2)
                    bankroll = round(bankroll + amt, 2)
                elif e.get("type") == "withdraw":
                    # amount is negative
                    stakes[uid] = max(0.0, round(stakes[uid] + amt, 2))
                    bankroll = max(0.0, round(bankroll + amt, 2))
                continue

            house_pnl = float(item[1])
            snapshot = {
                uid: stake for uid, stake in stakes.items() if stake > 0
            }
            if house_pnl == 0:
                continue
            if bankroll <= 0 or not snapshot:
                # Keep moving the house side even if investor stake already hit 0,
                # so a later top-up does not inherit a wiped 100% ownership path.
                bankroll = max(0.0, round(bankroll + house_pnl, 2))
                wiped = True
                continue
            # Correct share against pre-result reconstructed bankroll.
            for uid, stake in snapshot.items():
                share = stake / bankroll
                stakes[uid] = max(0.0, round(stake + house_pnl * share, 2))
            bankroll = max(0.0, round(bankroll + house_pnl, 2))
            if bankroll <= 0:
                wiped = True

        # Apply rebuilt stakes (create inactive-safe updates for known investors).
        existing = {
            int(d.get("discord_id") or d["_id"]): d
            for d in await investors_collection.find({}).to_list(None)
        }
        lines = [
            "**🔁 Rebuilt investor stakes from ledger**",
            (
                f"Starting bankroll: `{_fmt_money(starting_bankroll)}`"
                + (f" *({infer_note})*" if inferred else " *(manual)*")
            ),
            f"Anchor deposit: `{_fmt_money(first_funding_amount)}`",
            f"Replayed pool: `{_fmt_money(bankroll)}` · Apirone: `{_fmt_money(apirone)}`",
            f"Events replayed: `{len(replay_events)}` / `{len(events)}` · Game PnLs: `{game_pnl_count}`",
            "",
        ]
        if wiped:
            lines.append(
                "_Warning: pool hit `$0` during replay — later deposits may look like a fresh start. "
                "Re-run with `!rebuildstakes <usd>` if the starting bankroll is still wrong._"
            )
            lines.append("")
        now = datetime.utcnow()
        all_uids = set(stakes) | set(existing)
        if not all_uids:
            return False, "❌ No investors found to update."

        for uid in sorted(all_uids):
            new_stake = round(float(stakes.get(uid, 0.0)), 2)
            doc = existing.get(uid)
            before = round(float((doc or {}).get("stake_usd", 0) or 0), 2)
            if doc:
                await investors_collection.update_one(
                    {"_id": _uid(uid)},
                    {"$set": {"stake_usd": new_stake, "updated_at": now}},
                )
            elif new_stake > 0:
                await investors_collection.update_one(
                    {"_id": _uid(uid)},
                    {
                        "$set": {
                            "discord_id": uid,
                            "stake_usd": new_stake,
                            "active": True,
                            "updated_at": now,
                            "created_at": now,
                        }
                    },
                    upsert=True,
                )
            pct = (new_stake / bankroll * 100.0) if bankroll > 0 else 0.0
            delta = round(new_stake - before, 2)
            lines.append(
                f"• <@{uid}> `{_fmt_money(before)}` → `{_fmt_money(new_stake)}` "
                f"({delta:+.2f}, {pct:.1f}%)"
            )
            await investor_ledger_collection.insert_one({
                "user_id": uid,
                "type": "rebuild",
                "amount": delta,
                "stake_before": before,
                "stake_after": new_stake,
                "starting_bankroll": starting_bankroll,
                "bankroll_after": bankroll,
                "inferred_start": inferred,
                "created_at": now,
            })

        await set_pool_bankroll(bankroll, source="rebuild")
        # Seed LTC mark at current price so rebuild USD isn't immediately re-scaled.
        try:
            from bets import get_price_async

            price = float(await get_price_async("ltc"))
            if price > 0:
                await investor_meta_collection.update_one(
                    {"_id": HOUSE_META_ID},
                    {
                        "$set": {
                            "ltc_mark_price": price,
                            "updated_at": datetime.utcnow(),
                        }
                    },
                    upsert=True,
                )
        except Exception as exc:
            print(f"[investor] rebuild LTC mark seed failed: {exc}")
        if abs(bankroll - apirone) >= 1.0:
            lines.append("")
            lines.append(
                f"_Pool and Apirone differ by `{_fmt_money(bankroll - apirone)}`. "
                f"If the wallet had non-game flows, re-run "
                f"`!rebuildstakes <starting_usd>` with the house size right before the first deposit._"
            )
        print(
            f"[investor] rebuild start={starting_bankroll} "
            f"pool={bankroll} apirone={apirone} investors={len(stakes)}"
        )
        return True, "\n".join(lines)


async def build_investors_list_text():
    from services import get_house_balance_usd

    await mark_investor_stakes_to_ltc_price()
    investors = await list_active_investors()
    apirone_usd = await get_house_balance_usd(fresh=True)
    bankroll = await get_pool_bankroll(init_from_apirone=True)
    if not investors:
        return (
            f"**🏦 Investors**\n"
            f"Pool bankroll: `{_fmt_money(bankroll)}`\n"
            f"Apirone: `{_fmt_money(apirone_usd)}`\n"
            f"_No active investors._"
        )
    lines = [
        f"**🏦 Investors**",
        f"Pool bankroll: `{_fmt_money(bankroll)}` *(ownership denominator)*",
        f"Apirone: `{_fmt_money(apirone_usd)}`",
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
        pct = (stake / bankroll * 100.0) if bankroll > 0 else 0.0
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
    await mark_investor_stakes_to_ltc_price()
    doc = await get_investor(uid) or doc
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
    async with _investor_lock:
        await _mark_stakes_to_ltc_price_unlocked()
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
        # Deposit increases pool bankroll (LTC entered the house).
        bankroll = await adjust_pool_bankroll(usd, source="deposit")
        await investor_ledger_collection.insert_one({
            "user_id": uid,
            "type": "deposit",
            "amount": usd,
            "stake_after": stake,
            "bankroll_after": bankroll,
            "coin": coin,
            "coin_amount": coin_amount,
            "address": address,
            "created_at": datetime.utcnow(),
        })
        print(
            f"[investor] deposit user={uid} +${usd} → stake=${stake} "
            f"bankroll=${bankroll:.2f}"
        )
        return stake


def track_house_deposit_address(address, coin="ltc"):
    if not address:
        return
    key = str(address).strip()
    existing = _tracked_house_deposit_addresses.get(key)
    if existing:
        return
    _tracked_house_deposit_addresses[key] = {
        "coin": (coin or "ltc").lower(),
        "last_balance": None,
        "seen_receipt_ids": None,
    }


async def ensure_house_deposit_address():
    """
    Create/reuse the dedicated house LTC deposit address.
    Never credits investor stakes. Pool rises only if Apirone exceeds pool.
    Returns (ok, message).
    """
    from services import create_apirone_address, get_house_balance_usd

    doc = await investor_meta_collection.find_one({"_id": HOUSE_META_ID}) or {}
    address = (doc.get("deposit_address") or "").strip() or None
    if not address:
        address = await create_apirone_address("ltc")
        if not address:
            return False, "❌ Failed to generate house LTC deposit address. Try again later."
        await investor_meta_collection.update_one(
            {"_id": HOUSE_META_ID},
            {
                "$set": {
                    "deposit_address": address,
                    "updated_at": datetime.utcnow(),
                }
            },
            upsert=True,
        )
    track_house_deposit_address(address, "ltc")
    bankroll = await get_pool_bankroll(init_from_apirone=True)
    apirone = round(float(await get_house_balance_usd(fresh=True) or 0), 2)
    return True, "\n".join([
        "**🏦 House deposit**",
        f"Send **LTC** to: `{address}`",
        f"**Investor pool:** `{_fmt_money(bankroll)}`",
        f"**Apirone / !housebal:** `{_fmt_money(apirone)}`",
        "No investor stake change.",
        "Pool increases only if Apirone goes above the pool after the deposit.",
    ])


async def credit_house_deposit(usd, *, coin_amount=None, coin="ltc", address=None):
    """
    House top-up: never touches investor stakes.

    Raises investor pool only when live Apirone exceeds the current pool
    (pool catches up to Apirone). If Apirone stays at/below the pool, the
    deposit still hits !housebal but the accounting pool is unchanged.

    Returns dict: received_usd, pool_delta, bankroll, apirone.
    """
    from services import get_house_balance_usd, invalidate_account_balance_cache

    usd = round(float(usd or 0), 2)
    if usd <= 0:
        return {
            "received_usd": 0.0,
            "pool_delta": 0.0,
            "bankroll": 0.0,
            "apirone": 0.0,
        }

    async with _investor_lock:
        await _mark_stakes_to_ltc_price_unlocked()
        pool_before = await get_pool_bankroll(init_from_apirone=True)
        invalidate_account_balance_cache()
        apirone = round(float(await get_house_balance_usd(fresh=True) or 0), 2)

        # Only lift the pool when the live wallet is above accounting bankroll.
        if apirone > pool_before:
            pool_delta = round(apirone - pool_before, 2)
            bankroll = await set_pool_bankroll(apirone, source="house_deposit")
        else:
            pool_delta = 0.0
            bankroll = pool_before

        await investor_ledger_collection.insert_one({
            "user_id": None,
            "type": "house_deposit",
            "amount": pool_delta,  # pool impact only (rebuild-safe)
            "received_usd": usd,
            "pool_before": pool_before,
            "bankroll_after": bankroll,
            "apirone_usd": apirone,
            "coin": coin,
            "coin_amount": coin_amount,
            "address": address,
            "created_at": datetime.utcnow(),
        })
        print(
            f"[house] deposit received=${usd:.2f} apirone=${apirone:.2f} "
            f"pool {pool_before:.2f}->{bankroll:.2f} "
            f"(delta=${pool_delta:.2f}) addr={address}"
        )
        return {
            "received_usd": usd,
            "pool_delta": pool_delta,
            "bankroll": bankroll,
            "apirone": apirone,
        }


async def apply_house_withdraw_to_pool(usd, *, coin=None, address=None):
    """
    After admin house capital leaves Apirone: shrink investor pool only.
    Investor stakes are unchanged, so their ownership % rises.
    """
    usd = round(float(usd or 0), 2)
    if usd <= 0:
        return {
            "pool_delta": 0.0,
            "bankroll": await get_pool_bankroll(init_from_apirone=True),
        }

    async with _investor_lock:
        await _mark_stakes_to_ltc_price_unlocked()
        pool_before = await get_pool_bankroll(init_from_apirone=True)
        bankroll = await adjust_pool_bankroll(-usd, source="house_withdraw")
        pool_delta = round(bankroll - pool_before, 2)
        await investor_ledger_collection.insert_one({
            "user_id": None,
            "type": "house_withdraw",
            "amount": pool_delta,  # negative
            "withdrawn_usd": usd,
            "pool_before": pool_before,
            "bankroll_after": bankroll,
            "coin": coin,
            "address": address,
            "created_at": datetime.utcnow(),
        })
        print(
            f"[house] withdraw ${usd:.2f} → pool {pool_before:.2f}->{bankroll:.2f} "
            f"(delta=${pool_delta:.2f}) addr={address}"
        )
        return {
            "pool_delta": pool_delta,
            "bankroll": bankroll,
            "pool_before": pool_before,
        }


async def hydrate_investor_deposit_trackers():
    """Load active investor + house deposit addresses into the in-memory poller map."""
    # Seed accounting bankroll once if missing (before any settle can race Apirone).
    try:
        await get_pool_bankroll(init_from_apirone=True)
    except Exception as exc:
        print(f"[investor] pool bankroll hydrate failed: {exc}")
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
    try:
        meta = await investor_meta_collection.find_one({"_id": HOUSE_META_ID}) or {}
        house_addr = (meta.get("deposit_address") or "").strip()
        if house_addr:
            track_house_deposit_address(house_addr, "ltc")
    except Exception as exc:
        print(f"[house] deposit address hydrate failed: {exc}")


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
    Split house P/L across active investors by stake / pool bankroll.

    Concurrent tickets are safe: one global lock, then
      share = stake / bankroll_before
      stake += house_pnl * share
      bankroll += house_pnl
    so game B always sees bankroll/stakes after game A.
    """
    from bets import get_match_bets

    his_bet_usd, my_bet_usd, _coin, rakeback = get_match_bets(form)
    house_pnl = house_pnl_from_match(self_won, his_bet_usd, my_bet_usd, rakeback)
    if house_pnl == 0:
        return

    async with _investor_lock:
        await _mark_stakes_to_ltc_price_unlocked()
        house_usd = await get_pool_bankroll(init_from_apirone=True)
        if house_usd <= 0:
            print(f"[investor] skip PnL — bankroll={house_usd}")
            return

        investors = await list_active_investors()
        if not investors:
            # Still move pool bankroll with house PnL so % stays coherent later.
            await set_pool_bankroll(house_usd + house_pnl, source="pnl_no_investors")
            return

        channel_id = form.get("ticket_channel_id")
        print(
            f"[investor] apply PnL house_pnl={house_pnl:+.2f} "
            f"bankroll=${house_usd:.2f} investors={len(investors)}"
        )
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
                "bankroll_src": "pool",
                "share": round(share, 6),
                "self_won": bool(self_won),
                "channel_id": int(channel_id) if channel_id else None,
                "created_at": datetime.utcnow(),
            })
            print(
                f"[investor] pnl user={uid} delta={delta:+.2f} "
                f"stake {stake:.2f}->{new_stake:.2f} "
                f"share={share:.4%} house_pnl={house_pnl:+.2f} "
                f"bankroll=${house_usd:.2f}"
            )

        new_bankroll = await set_pool_bankroll(
            house_usd + house_pnl, source="pnl"
        )
        print(f"[investor] pool bankroll ${house_usd:.2f} → ${new_bankroll:.2f}")


async def investor_withdraw(discord_id, usd_amount, ltc_address):
    """
    Deduct stake then send LTC from house wallet. Refunds stake if transfer fails.
    Returns (ok, message).
    """
    address = (ltc_address or "").strip()
    if not address:
        return False, "❌ Missing LTC address."

    raw = str(usd_amount or "").strip().lower()
    remaining = None
    usd = None
    uid = None

    async with _investor_lock:
        await _mark_stakes_to_ltc_price_unlocked()
        doc = await get_investor(discord_id)
        if not doc or not doc.get("active"):
            return False, "❌ You are not an active investor."

        uid = int(doc.get("discord_id") or discord_id)
        balance = round(float(doc.get("stake_usd", 0) or 0), 2)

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
        # Withdraw removes capital from the house pool.
        await adjust_pool_bankroll(-usd, source="withdraw")

    from services import admin_withdraw_usd

    ok, msg = await admin_withdraw_usd("ltc", address, usd)
    if not ok:
        async with _investor_lock:
            refunded = await investors_collection.find_one_and_update(
                {"_id": _uid(uid)},
                {
                    "$inc": {"stake_usd": usd},
                    "$set": {"updated_at": datetime.utcnow()},
                },
                return_document=True,
            )
            restored = round(
                float((refunded or {}).get("stake_usd", remaining + usd) or 0), 2
            )
            await investors_collection.update_one(
                {"_id": _uid(uid)},
                {"$set": {"stake_usd": restored}},
            )
            bankroll = await adjust_pool_bankroll(usd, source="withdraw_refund")
            await investor_ledger_collection.insert_one({
                "user_id": uid,
                "type": "withdraw_failed_refund",
                "amount": usd,
                "stake_after": restored,
                "bankroll_after": bankroll,
                "address": address,
                "error": msg,
                "created_at": datetime.utcnow(),
            })
        return False, msg

    bankroll = await get_pool_bankroll(init_from_apirone=False)
    await investor_ledger_collection.insert_one({
        "user_id": uid,
        "type": "withdraw",
        "amount": -usd,
        "stake_after": remaining,
        "bankroll_after": bankroll,
        "address": address,
        "created_at": datetime.utcnow(),
    })
    return True, (
        f"✅ Withdrew **{_fmt_money(usd)}** LTC to `{address}`\n"
        f"**Remaining stake:** `{_fmt_money(remaining)}`"
    )
