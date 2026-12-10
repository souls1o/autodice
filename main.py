import discord
from discord.ext import commands, tasks
import asyncio
import time
import config
from forms import (
    build_dm_gamemodes_text,
    build_dm_help_text,
    handle_bot_added_to_channel,
    handle_form_step,
    handle_global_listeners,
    handle_ticket_command,
    is_cf_command,
    is_roll_command,
    message_references_bot,
    should_process_channel,
    start_ticket_form,
    was_bot_added_to_channel,
)
from games import DA_HOOD_BOT_ID, after_cf_command_registered, handle_da_hood_message, handle_user_roll, note_mm_cf_command, start_game
from message_queue import reply_message, send_channel, start_send_worker
from services import get_house_balance_text, build_stats_text, build_ticket_stats_text, build_history_text, get_wallets
from state import (
    active_forms,
    clear_ticket_session,
    clear_auto_post_channel_override,
    get_auto_post_channel_id,
    get_form,
    get_ticket_session,
    is_auto_post_channel_manual,
    is_maintenance_mode,
    is_ticket_channel,
    set_auto_post_channel_id,
    ticket_sessions,
    toggle_maintenance,
)

bot = commands.Bot(command_prefix="!", self_bot=True)
_auto_post_index = 0
_last_auto_post_at = 0.0  # monotonic; blocks reconnect/restart spam


def next_auto_post_message():
    """Return the next AUTO_POST_MESSAGES entry in order, wrapping to the start."""
    global _auto_post_index
    messages = getattr(config, "AUTO_POST_MESSAGES", None) or []
    if not messages:
        legacy = getattr(config, "AUTO_POST_MESSAGE", "")
        return legacy
    msg = messages[_auto_post_index % len(messages)]
    _auto_post_index = (_auto_post_index + 1) % len(messages)
    return msg


def _find_lf_players_channel():
    target = config.AUTO_POST_CHANNEL_NAME.lower()
    for guild in bot.guilds:
        if not config.is_allowed_guild(guild):
            continue
        for channel in guild.text_channels:
            if channel.name.lower() == target:
                return channel
    return None


async def resolve_auto_post_channel():
    channel_id = get_auto_post_channel_id()
    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden):
            channel = None
        except discord.HTTPException:
            channel = None

    if channel is not None:
        return channel

    if is_auto_post_channel_manual():
        return None

    channel = _find_lf_players_channel()
    if channel is None:
        return None

    if channel.id != channel_id:
        set_auto_post_channel_id(channel.id)
        print(f"[auto_post] switched to #{channel.name} (`{channel.id}`)")
    return channel


async def send_auto_post(*, force=False):
    global _last_auto_post_at
    now = time.monotonic()
    interval = float(getattr(config, "AUTO_POST_INTERVAL", 300) or 300)
    # Reconnects / on_ready restarts used to fire an ad immediately — enforce gap.
    if not force and _last_auto_post_at and (now - _last_auto_post_at) < interval:
        remaining = interval - (now - _last_auto_post_at)
        print(f"[auto_post] skipped (cooldown {remaining:.0f}s left)")
        return

    channel = await resolve_auto_post_channel()
    if channel is None:
        channel_id = get_auto_post_channel_id()
        if is_auto_post_channel_manual():
            print(f"[auto_post] cannot resolve manual channel `{channel_id}`")
        else:
            print(f"[auto_post] no #{config.AUTO_POST_CHANNEL_NAME} channel found")
        return

    if channel is not None and not config.is_allowed_guild(getattr(channel, "guild", None)):
        return

    content = next_auto_post_message()
    try:
        await send_channel(channel, content)
        _last_auto_post_at = time.monotonic()
    except (discord.NotFound, discord.Forbidden) as exc:
        print(f"[auto_post] send failed in #{getattr(channel, 'name', '?')} (`{channel.id}`): {exc}")
        if is_auto_post_channel_manual():
            return
        fallback = _find_lf_players_channel()
        if fallback is None or fallback.id == channel.id:
            return
        set_auto_post_channel_id(fallback.id)
        print(f"[auto_post] switched to #{fallback.name} (`{fallback.id}`)")
        try:
            await send_channel(fallback, content)
            _last_auto_post_at = time.monotonic()
        except (discord.NotFound, discord.Forbidden) as retry_exc:
            print(f"[auto_post] fallback send failed: {retry_exc}")


def ensure_auto_post():
    if auto_post.is_running():
        return
    try:
        auto_post.start()
        print("[auto_post] task started")
    except RuntimeError as exc:
        # Already started / racing another ensure — ignore.
        print(f"[auto_post] start skipped: {exc}")


@bot.event
async def on_ready():
    print(f"✅ Selfbot logged in as {bot.user} (ID: {bot.user.id})")
    from users import set_self_user_id
    set_self_user_id(bot.user.id)
    start_send_worker()
    # Only ensure the loop is alive — do not post here (loop handles cadence).
    ensure_auto_post()
    if not watchdog.is_running():
        watchdog.start()
    if not deposit_poll.is_running():
        deposit_poll.start()

    async def _backfill_level_rewards():
        from users import backfill_all_level_rewards
        try:
            users_n, total = await backfill_all_level_rewards()
            if users_n:
                print(f"[level_rewards] backfilled {users_n} users (${total:.2f} total)")
        except Exception as exc:
            print(f"[level_rewards] backfill failed: {exc}")

    async def _ensure_history_index():
        from services import history_collection
        try:
            await history_collection.create_index(
                [("user_id", 1), ("created_at", -1)],
                name="user_history_created",
            )
        except Exception as exc:
            print(f"[history] index ensure failed: {exc}")

    async def _prefetch_prices():
        from bets import get_price_async
        try:
            await asyncio.gather(
                get_price_async("btc"),
                get_price_async("eth"),
                get_price_async("ltc"),
            )
        except Exception as exc:
            print(f"[prices] prefetch failed: {exc}")

    asyncio.create_task(_backfill_level_rewards())
    asyncio.create_task(_ensure_history_index())
    asyncio.create_task(_prefetch_prices())


@bot.event
async def on_disconnect():
    print("⚠️ Disconnected from Discord gateway — reconnecting...")


@bot.event
async def on_resumed():
    print("✅ Session resumed")
    # Keep the loop alive only — cooldown in send_auto_post prevents ad spam.
    ensure_auto_post()


@tasks.loop(seconds=config.AUTO_POST_INTERVAL)
async def auto_post():
    try:
        if is_maintenance_mode():
            return
        await send_auto_post()
    except discord.HTTPException as exc:
        print(f"[auto_post] HTTP error ({exc.status}): {exc}")
    except Exception as exc:
        print(f"[auto_post] error: {exc}")


@auto_post.before_loop
async def before_auto_post():
    await bot.wait_until_ready()
    # First iteration of tasks.loop runs immediately after before_loop.
    # Wait a full interval first so reconnect restarts don't blast an ad.
    await asyncio.sleep(float(getattr(config, "AUTO_POST_INTERVAL", 300) or 300))


@auto_post.error
async def auto_post_error(exc):
    print(f"[auto_post] task error: {exc}")


@tasks.loop(minutes=2)
async def watchdog():
    if not bot.is_ready():
        return
    if not auto_post.is_running():
        print("[watchdog] auto_post stopped — restarting")
        ensure_auto_post()
    if not deposit_poll.is_running():
        print("[watchdog] deposit_poll stopped — restarting")
        deposit_poll.start()


@watchdog.before_loop
async def before_watchdog():
    await bot.wait_until_ready()


@tasks.loop(seconds=15)
async def deposit_poll():
    if not bot.is_ready():
        return
    try:
        from services import poll_ticket_deposit_addresses
        await poll_ticket_deposit_addresses(bot)
    except Exception as exc:
        print(f"[deposit_poll] failed: {exc}")


@deposit_poll.before_loop
async def before_deposit_poll():
    await bot.wait_until_ready()


@bot.event
async def on_guild_channel_create(channel):
    if isinstance(channel, discord.TextChannel) and was_bot_added_to_channel(channel, bot.user):
        await handle_bot_added_to_channel(bot, channel)


@bot.event
async def on_guild_channel_update(before, after):
    if isinstance(after, discord.TextChannel) and was_bot_added_to_channel(after, bot.user, before):
        await handle_bot_added_to_channel(bot, after)


@bot.event
async def on_guild_channel_delete(channel):
    if channel.id == get_auto_post_channel_id():
        clear_auto_post_channel_override()
        print(f"[auto_post] channel deleted — will look for #{config.AUTO_POST_CHANNEL_NAME}")
    # Ticket close → post batched vouch for the last confirmer.
    try:
        from postgame import flush_pending_vouch

        form = active_forms.get(channel.id)
        session = ticket_sessions.get(channel.id)
        if form or session:
            await flush_pending_vouch(
                getattr(channel, "guild", None),
                form=form,
                session=session,
                bot=bot,
            )
    except Exception as exc:
        print(f"[vouch] flush on channel delete failed: {exc}")
    clear_ticket_session(channel.id)


@bot.event
async def on_message(message: discord.Message):
    # Selfbot: ignore own non-command chat (avoid loops). Self may use any !command
    # in DMs and tickets (admin / MM / investor / ticket).
    if message.author == bot.user:
        content = (message.content or "").strip()
        if not content.startswith("!"):
            return

    try:
        await _handle_message(message)
    except Exception as exc:
        print(f"[on_message] error in #{getattr(message.channel, 'name', '?')}: {exc}")
        try:
            from notifications import notify_admin_error
            await notify_admin_error(
                bot,
                "on_message",
                exc,
                channel=message.channel,
                extra=f"author={message.author.id} content={(message.content or '')[:200]}",
            )
        except Exception as notify_exc:
            print(f"[on_message] error notify failed: {notify_exc}")


async def _handle_message(message: discord.Message):
    if isinstance(message.channel, discord.DMChannel):
        from users import is_self_or_admin

        content = message.content.strip().lower()
        _is_admin = is_self_or_admin(message.author.id, bot)

        if content == "!help":
            from investors import is_active_investor
            from users import user_has_mm_role
            is_mm = await user_has_mm_role(bot, message.author.id, member=message.author)
            is_investor = await is_active_investor(message.author.id) or _is_admin
            await reply_message(
                message,
                build_dm_help_text(
                    message.author.id,
                    is_mm=is_mm,
                    is_investor=is_investor,
                    # Show admin section for self even if ADMIN_USER_ID differs.
                    force_admin=_is_admin,
                ),
            )
            return
        if content.startswith("!profile"):
            from users import resolve_profile_command
            parts = message.content.strip().split(maxsplit=1)
            raw_args = parts[1] if len(parts) > 1 else None
            try:
                text, err = await asyncio.wait_for(
                    resolve_profile_command(
                        message.author.id,
                        raw_args,
                        mentions=message.mentions,
                    ),
                    timeout=8.0,
                )
            except Exception as exc:
                print(f"[dm] !profile failed for {message.author.id}: {exc}")
                await reply_message(
                    message,
                    "❌ Could not load profile (database timeout). Try again in a moment.",
                )
                return
            if err:
                await reply_message(message, err)
                return
            await reply_message(message, text)
            return
        if content == "!tip":
            from users import build_tip_text, user_has_mm_role
            if not await user_has_mm_role(bot, message.author.id, member=message.author):
                await reply_message(message, "❌ MM only command.")
                return
            try:
                text = await asyncio.wait_for(
                    build_tip_text(message.author.id),
                    timeout=8.0,
                )
            except Exception as exc:
                print(f"[dm] !tip failed for {message.author.id}: {exc}")
                await reply_message(message, "❌ Could not load tip balance.")
                return
            await reply_message(message, text)
            return
        if content == "!gamemodes":
            await reply_message(message, build_dm_gamemodes_text())
            return
        if content in ("!lb", "!leaderboard") or content.startswith("!lb ") or content.startswith("!leaderboard "):
            from users import build_leaderboard_text, parse_leaderboard_timeframe
            parts = message.content.strip().split()
            timeframe = parse_leaderboard_timeframe(parts[1] if len(parts) > 1 else None)
            try:
                text = await asyncio.wait_for(build_leaderboard_text(timeframe), timeout=8.0)
            except Exception as exc:
                print(f"[dm] !leaderboard failed: {exc}")
                await reply_message(
                    message,
                    "❌ Could not load leaderboard (database timeout). Try again in a moment.",
                )
                return
            await reply_message(message, text)
            return
        if content == "!history" or content.startswith("!history "):
            parts = message.content.strip().split()
            page = 1
            if len(parts) >= 2:
                try:
                    page = int(parts[1])
                except ValueError:
                    await reply_message(message, "Usage: `!history [page]`")
                    return
            try:
                text = await asyncio.wait_for(
                    build_history_text(message.author.id, page),
                    timeout=8.0,
                )
            except Exception as exc:
                print(f"[dm] !history failed: {exc}")
                await reply_message(
                    message,
                    "❌ Could not load history (database timeout). Try again in a moment.",
                )
                return
            await reply_message(message, text)
            return
        if content in ("!housebal", "!hb"):
            await reply_message(message, await get_house_balance_text())
            return
        if _is_admin and content == "!deposit":
            from investors import ensure_house_deposit_address

            try:
                _ok, text = await asyncio.wait_for(
                    ensure_house_deposit_address(), timeout=15.0
                )
            except Exception as exc:
                print(f"[dm] !deposit failed: {exc}")
                await reply_message(
                    message, "❌ Could not load house deposit address (timeout or error)."
                )
                return
            await reply_message(message, text)
            return

        if content == "!stats" and _is_admin:
            await reply_message(message, await build_stats_text())
            return
        if content.startswith("!ticket"):
            parts = message.content.strip().split(maxsplit=1)
            if len(parts) < 2:
                await reply_message(message, "Usage: `!ticket <channel_id>`")
                return
            raw = parts[1].strip()
            if raw.startswith("<#") and raw.endswith(">"):
                raw = raw[2:-1]
            try:
                ticket_id = int(raw)
            except ValueError:
                await reply_message(message, "❌ Invalid ticket / channel id.")
                return
            try:
                text = await asyncio.wait_for(
                    build_ticket_stats_text(ticket_id),
                    timeout=8.0,
                )
            except Exception as exc:
                print(f"[dm] !ticket failed: {exc}")
                await reply_message(message, "❌ Could not load ticket stats (database timeout).")
                return
            if not text:
                await reply_message(
                    message,
                    f"❌ No games recorded for ticket `{ticket_id}`.",
                )
                return
            await reply_message(message, text)
            return
        if content.startswith("!withdraw"):
            parts = message.content.strip().split()
            if len(parts) == 3:
                try:
                    float(parts[1])
                    is_amount = True
                except ValueError:
                    is_amount = parts[1].strip().lower() == "all"
                if is_amount:
                    from investors import is_active_investor, investor_withdraw
                    from users import mm_withdraw_tip, user_has_mm_role

                    # Active investors: stake withdraw takes priority on 3-arg form.
                    if await is_active_investor(message.author.id):
                        try:
                            _ok, text = await asyncio.wait_for(
                                investor_withdraw(
                                    message.author.id, parts[1], parts[2]
                                ),
                                timeout=20.0,
                            )
                        except Exception as exc:
                            print(f"[dm] !withdraw (invest) failed: {exc}")
                            await reply_message(
                                message, "❌ Withdraw failed (timeout or error)."
                            )
                            return
                        await reply_message(message, text)
                        return
                    if await user_has_mm_role(
                        bot, message.author.id, member=message.author
                    ):
                        try:
                            _ok, text = await asyncio.wait_for(
                                mm_withdraw_tip(
                                    message.author.id, parts[1], parts[2]
                                ),
                                timeout=20.0,
                            )
                        except Exception as exc:
                            print(f"[dm] !withdraw (tip) failed: {exc}")
                            await reply_message(
                                message, "❌ Withdraw failed (timeout or error)."
                            )
                            return
                        await reply_message(message, text)
                        return
            if _is_admin:
                from services import admin_withdraw_usd
                if len(parts) < 4:
                    await reply_message(
                        message,
                        "Usage: `!withdraw <coin> <address> <usd>`\n"
                        "Examples: `!withdraw ltc LTxxxx… 25`\n"
                        "`!withdraw usdt@eth 0x… 50`  `!withdraw usdc@bnb 0x… 10`",
                    )
                    return
                coin, address, usd_raw = parts[1], parts[2], parts[3]
                try:
                    ok, text = await asyncio.wait_for(
                        admin_withdraw_usd(coin, address, usd_raw),
                        timeout=20.0,
                    )
                except Exception as exc:
                    print(f"[dm] !withdraw failed: {exc}")
                    await reply_message(message, "❌ Withdraw failed (timeout or error).")
                    return
                if ok:
                    # House capital out → shrink investor pool (stakes unchanged).
                    try:
                        from investors import apply_house_withdraw_to_pool

                        pool_info = await asyncio.wait_for(
                            apply_house_withdraw_to_pool(
                                usd_raw, coin=coin, address=address
                            ),
                            timeout=10.0,
                        )
                        text = (
                            f"{text}\n"
                            f"**Investor pool:** "
                            f"`${float(pool_info.get('pool_before') or 0):,.2f}` → "
                            f"`${float(pool_info.get('bankroll') or 0):,.2f}` "
                            f"(stakes unchanged)"
                        )
                    except Exception as exc:
                        print(f"[dm] !withdraw pool debit failed: {exc}")
                        text = (
                            f"{text}\n"
                            f"⚠️ Sent, but investor pool was not reduced — check logs."
                        )
                await reply_message(message, text)
                return
            await reply_message(
                message,
                "Usage: `!withdraw <usd_amount|all> <ltc_address>` "
                "*(investor stake or MM tip)*",
            )
            return
        if content == "!invest":
            from investors import add_investor, ensure_investor_deposit_address, is_active_investor

            try:
                if _is_admin and not await is_active_investor(message.author.id):
                    await add_investor(message.author.id)
                _ok, text = await asyncio.wait_for(
                    ensure_investor_deposit_address(message.author.id),
                    timeout=15.0,
                )
            except Exception as exc:
                print(f"[dm] !invest failed: {exc}")
                await reply_message(
                    message, "❌ Could not load investor deposit (timeout or error)."
                )
                return
            await reply_message(message, text)
            return
        if _is_admin and (
            content == "!addinvestor" or content.startswith("!addinvestor ")
        ):
            from investors import add_investor
            from users import parse_discord_user_id

            parts = message.content.strip().split(maxsplit=1)
            if len(parts) < 2:
                await reply_message(message, "Usage: `!addinvestor <user_id|@mention>`")
                return
            try:
                target_id = parse_discord_user_id(parts[1], mentions=message.mentions)
            except (TypeError, ValueError):
                await reply_message(message, "❌ Invalid user id / mention.")
                return
            try:
                _ok, text = await asyncio.wait_for(add_investor(target_id), timeout=8.0)
            except Exception as exc:
                print(f"[dm] !addinvestor failed: {exc}")
                await reply_message(message, "❌ Could not add investor (database timeout).")
                return
            await reply_message(message, text)
            return
        if _is_admin and (
            content == "!removeinvestor" or content.startswith("!removeinvestor ")
        ):
            from investors import remove_investor
            from users import parse_discord_user_id

            parts = message.content.strip().split(maxsplit=1)
            if len(parts) < 2:
                await reply_message(
                    message, "Usage: `!removeinvestor <user_id|@mention>`"
                )
                return
            try:
                target_id = parse_discord_user_id(parts[1], mentions=message.mentions)
            except (TypeError, ValueError):
                await reply_message(message, "❌ Invalid user id / mention.")
                return
            try:
                _ok, text = await asyncio.wait_for(
                    remove_investor(target_id), timeout=8.0
                )
            except Exception as exc:
                print(f"[dm] !removeinvestor failed: {exc}")
                await reply_message(
                    message, "❌ Could not remove investor (database timeout)."
                )
                return
            await reply_message(message, text)
            return
        if _is_admin and content == "!investors":
            from investors import build_investors_list_text

            try:
                text = await asyncio.wait_for(build_investors_list_text(), timeout=12.0)
            except Exception as exc:
                print(f"[dm] !investors failed: {exc}")
                await reply_message(
                    message, "❌ Could not load investors (timeout or error)."
                )
                return
            await reply_message(message, text)
            return
        if _is_admin and (
            content == "!setinvestorstake" or content.startswith("!setinvestorstake ")
        ):
            from investors import set_investor_stake
            from users import parse_discord_user_id

            parts = message.content.strip().split()
            if len(parts) < 3:
                await reply_message(
                    message,
                    "Usage: `!setinvestorstake <user_id|@mention> <usd>`\n"
                    "Sets absolute stake (fix bad PnL). Pool bankroll unchanged.",
                )
                return
            try:
                target_id = parse_discord_user_id(parts[1], mentions=message.mentions)
                stake_usd = float(parts[2])
            except (TypeError, ValueError):
                await reply_message(message, "❌ Invalid user id / mention or amount.")
                return
            try:
                _ok, text = await asyncio.wait_for(
                    set_investor_stake(target_id, stake_usd), timeout=8.0
                )
            except Exception as exc:
                print(f"[dm] !setinvestorstake failed: {exc}")
                await reply_message(
                    message, "❌ Could not set investor stake (timeout or error)."
                )
                return
            await reply_message(message, text)
            return
        if _is_admin and content == "!syncbankroll":
            from investors import sync_pool_bankroll_from_apirone

            try:
                _ok, text = await asyncio.wait_for(
                    sync_pool_bankroll_from_apirone(), timeout=15.0
                )
            except Exception as exc:
                print(f"[dm] !syncbankroll failed: {exc}")
                await reply_message(
                    message, "❌ Could not sync pool bankroll (timeout or error)."
                )
                return
            await reply_message(message, text)
            return
        if _is_admin and (
            content == "!rebuildstakes" or content.startswith("!rebuildstakes ")
        ):
            from investors import rebuild_investor_stakes_from_ledger

            parts = message.content.strip().split()
            starting = None
            if len(parts) >= 2:
                try:
                    starting = float(parts[1])
                except ValueError:
                    await reply_message(
                        message,
                        "Usage: `!rebuildstakes` or `!rebuildstakes <starting_bankroll_usd>`\n"
                        "Replays deposits + game PnL with correct share math.",
                    )
                    return
            try:
                _ok, text = await asyncio.wait_for(
                    rebuild_investor_stakes_from_ledger(starting), timeout=30.0
                )
            except Exception as exc:
                print(f"[dm] !rebuildstakes failed: {exc}")
                await reply_message(
                    message, "❌ Could not rebuild stakes (timeout or error)."
                )
                return
            await reply_message(message, text)
            return
        if _is_admin and (
            content == "!ban" or content.startswith("!ban ")
        ):
            from users import ban_user, parse_discord_user_id

            parts = message.content.strip().split(maxsplit=1)
            if len(parts) < 2:
                await reply_message(message, "Usage: `!ban <user_id|@mention>`")
                return
            try:
                target_id = parse_discord_user_id(parts[1], mentions=message.mentions)
            except (TypeError, ValueError):
                await reply_message(message, "❌ Invalid user id / mention.")
                return
            try:
                _ok, text = await asyncio.wait_for(
                    ban_user(target_id, banned_by=message.author.id),
                    timeout=8.0,
                )
            except Exception as exc:
                print(f"[dm] !ban failed: {exc}")
                await reply_message(message, "❌ Could not ban user (database timeout).")
                return
            await reply_message(message, text)
            return
        if _is_admin and (
            content == "!unban" or content.startswith("!unban ")
        ):
            from users import parse_discord_user_id, unban_user

            parts = message.content.strip().split(maxsplit=1)
            if len(parts) < 2:
                await reply_message(message, "Usage: `!unban <user_id|@mention>`")
                return
            try:
                target_id = parse_discord_user_id(parts[1], mentions=message.mentions)
            except (TypeError, ValueError):
                await reply_message(message, "❌ Invalid user id / mention.")
                return
            try:
                _ok, text = await asyncio.wait_for(unban_user(target_id), timeout=8.0)
            except Exception as exc:
                print(f"[dm] !unban failed: {exc}")
                await reply_message(message, "❌ Could not unban user (database timeout).")
                return
            await reply_message(message, text)
            return
        if _is_admin and content.startswith("!add-wager"):
            # Usage: !add-wager <amount> [user_id|@mention]
            from users import admin_add_wager, parse_discord_user_id
            parts = message.content.strip().split()
            if len(parts) < 2:
                await reply_message(
                    message,
                    "Usage: `!add-wager <amount> [user_id|@mention]`\n"
                    "Omit user to add wager to yourself.",
                )
                return
            try:
                amount = float(parts[1])
            except ValueError:
                await reply_message(message, "❌ Amount must be a number.")
                return
            target_id = message.author.id
            if len(parts) >= 3:
                try:
                    target_id = parse_discord_user_id(
                        parts[2],
                        mentions=message.mentions,
                    )
                except (TypeError, ValueError):
                    await reply_message(message, "❌ Invalid user id / mention.")
                    return
            try:
                ok, text = await asyncio.wait_for(
                    admin_add_wager(target_id, amount),
                    timeout=8.0,
                )
            except Exception as exc:
                print(f"[dm] !add-wager failed: {exc}")
                await reply_message(message, "❌ Could not update wager (database timeout).")
                return
            await reply_message(message, text)
            return
        if message.content == "!wallet" and _is_admin:
            wallets = await get_wallets()
            lines = ["**Wallets:**"]
            for w in wallets.get("wallets", []):
                lines.append(f"**{w['currency'].upper()}:** `{w['address']}` | Balance: {w.get('balance', 0)}")
            await reply_message(message, "\n".join(lines))
            return
        if message.content.strip().lower() == "!toggle maintenance" and _is_admin:
            enabled = toggle_maintenance()
            status = "enabled" if enabled else "disabled"
            await reply_message(message, f"Maintenance mode is {status}.")
            return
        if _is_admin and message.content.strip().lower().startswith("!setchannel"):
            parts = message.content.strip().split(maxsplit=1)
            if len(parts) < 2:
                await reply_message(message, "Usage: `!setchannel <channel_id>`")
                return
            raw = parts[1].strip()
            if raw.startswith("<#") and raw.endswith(">"):
                raw = raw[2:-1]
            try:
                channel_id = int(raw)
            except ValueError:
                await reply_message(message, "❌ Invalid channel ID.")
                return
            set_auto_post_channel_id(channel_id, manual=True)
            label = f"`{channel_id}`"
            channel = bot.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await bot.fetch_channel(channel_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    channel = None
            if channel is not None:
                label = f"#{channel.name} (`{channel_id}`)"
            reply = f"✅ Auto-post channel set to {label}."
            if channel is None:
                reply += "\n⚠️ Could not verify that channel — posting will retry on the next interval."
            await reply_message(message, reply)
            if not is_maintenance_mode():
                asyncio.create_task(send_auto_post())
            return

    if not isinstance(message.channel, discord.DMChannel):
        if message.guild and not config.is_allowed_guild(message.guild):
            return

    if not isinstance(message.channel, discord.TextChannel):
        return

    if not should_process_channel(message.channel, message, bot.user):
        return

    if is_ticket_channel(message.channel):
        if await handle_ticket_command(message, bot.user, bot):
            return

    channel_id = message.channel.id
    form = get_form(channel_id)

    if is_roll_command(message.content) and form and form.get("game_state", {}).get("game_type") == "dice":
        if message.author.id == form["ticket_user_id"]:
            await handle_user_roll(message, form, bot.user)
        return

    if form and "game_state" in form:
        state = form["game_state"]
        if state.get("game_type") == "coinflip":
            if is_cf_command(message.content):
                if note_mm_cf_command(message, form):
                    await after_cf_command_registered(message.channel, form, bot.user, bot)
                return
            if message.embeds:
                await handle_da_hood_message(message, form, bot.user, bot)
                return
        if state.get("game_type") == "dice" and message.author.bot and (
            state.get("waiting_for_embed")
            or state.get("bot_roll_in_flight")
            or state.get("scoring")
            or state.get("pending_bot_total") is not None
            or state.get("awaiting_user_after_bot")
            or state.get("user_totals_queue")
            or state.get("prefetched_user_totals")
            or state.get("queued_user_roll_ids")
        ):
            await handle_da_hood_message(message, form, bot.user, bot)
            return
        if state.get("game_type") == "dice" and message.author.id == DA_HOOD_BOT_ID:
            await handle_da_hood_message(message, form, bot.user, bot)
            return

    form = get_form(channel_id)
    if form and not form.get("game_state") and not form.get("waiting_for_rerun") and not form.get("waiting_for_rerun_bet") and not form.get("waiting_for_confirm"):
        await handle_form_step(message, form, bot.user)

    if channel_id not in active_forms:
        # After a game / "no" to rerun, don't restart the form on random chat —
        # only a bot ping (or !rerun, handled above) may start again.
        session = get_ticket_session(channel_id)
        needs_ping = (
            session.get("require_bot_ping")
            or session.get("game_started")
            or float(session.get("winnings_usd", 0) or 0) > 0
        )
        if needs_ping and not message_references_bot(message, bot.user):
            return
        await start_ticket_form(message.channel, bot.user, bot)
        return

    await handle_global_listeners(message, bot.user, start_game, bot)


if __name__ == "__main__":
    token = config.DISCORD_TOKEN
    if not token:
        token = input("Paste your Discord User Token: ")
    bot.run(token)
