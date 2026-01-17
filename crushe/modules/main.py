import time
import random
import string
import asyncio
from pyrogram import filters, Client
from crushe import app
from config import API_ID, API_HASH, FREEMIUM_LIMIT, PREMIUM_LIMIT, OWNER_ID, SECONDS
from crushe.core.get_func import get_msg
from crushe.core.func import *
from crushe.core.mongo import db
from crushe.modules.shrink import is_user_verified
from pyrogram.errors import FloodWait, UserNotParticipant
from requests.exceptions import ConnectionError, Timeout, RequestException
from datetime import datetime, timedelta
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
# Import error handling utilities
from crushe.core.error_handler import safe_execute, retry_with_backoff, exponential_backoff

async def generate_random_name(length=8):
    return ''.join(random.choices(string.ascii_lowercase, k=length))


users_loop = {}
interval_set = {}
batch_mode = {}

async def process_and_upload_link(userbot, user_id, msg_id, link, retry_count, message):
    try:
        # Import error handling utilities
        from crushe.core.error_handler import safe_execute
        
        # Check if we're dealing with a private channel that requires userbot
        is_private_channel = 't.me/c/' in link or 't.me/b/' in link
        
        if is_private_channel and not userbot:
            try:
                await app.edit_message_text(message.chat.id, msg_id, 
                    "Error: You need to login first using /login to access private channels.")
            except Exception:
                pass
            return
        
        # For public channels without userbot, we can use a different approach
        if not userbot and 't.me/' in link and not is_private_channel:
            try:
                # Extract chat and message ID from the link
                parts = link.split('/')
                chat_id = parts[-2]
                message_id = int(parts[-1]) + int(retry_count)
                
                # Try to use the bot to copy the message directly
                await app.edit_message_text(message.chat.id, msg_id, "Trying to copy message directly...")
                
                # For public channels, we can use copy_message
                await copy_message_with_chat_id(app, user_id, chat_id, message_id)
                await asyncio.sleep(3.5)
                return
            except Exception as e:
                await app.edit_message_text(message.chat.id, msg_id, 
                    f"Failed to copy public message: {str(e)}\nYou may need to /login to access this content.")
                return
        
        # Use safe_execute to handle FloodWait and other errors
        await safe_execute(get_msg, userbot, user_id, msg_id, link, retry_count, message)
        await asyncio.sleep(3.5)
    finally:
        # Auto-delete the "Processing..." message regardless of outcome.
        try:
            await app.delete_messages(message.chat.id, msg_id)
        except Exception:
            pass


async def check_interval(user_id, freecheck):
    if freecheck != 1 or await is_user_verified(user_id):  
        return True, None

    now = datetime.now()

    if user_id in interval_set:
        cooldown_end = interval_set[user_id]
        if now < cooldown_end:
            remaining_time = (cooldown_end - now).seconds // 60
            return False, f"Please wait {remaining_time} minute(s) before sending another link. Alternatively, purchase premium for instant access.\n\n> Hey 👋 You can use /token to use the bot free for 3 hours without any time limit."
        else:
            del interval_set[user_id]  

    return True, None

async def set_interval(user_id, interval_minutes=5):
    now = datetime.now()
    interval_set[user_id] = now + timedelta(minutes=interval_minutes)


@app.on_message(filters.regex(r'https?://(?:www\.)?t\.me/[^\s]+') & filters.private)
@retry_with_backoff(max_retries=3, initial_delay=1.0, max_delay=SECONDS)
async def single_link(_, message):
    from crushe.core.error_handler import ConnectionManager, retry_with_backoff, safe_execute
    
    user_id = message.chat.id
    if user_id in batch_mode:
        return

    if users_loop.get(user_id, False):
        await message.reply(
            "You already have an ongoing process. Please wait for it to finish or cancel it with /cancel."
        )
        return    

    freecheck = await chk_user(message, user_id)
    if freecheck == 1 and FREEMIUM_LIMIT == 0 and user_id not in OWNER_ID:
        await message.reply("Freemium service is currently not available. Upgrade to premium for access.")
        return

    can_proceed, response_message = await check_interval(user_id, freecheck)
    if not can_proceed:
        await message.reply(response_message)
        return

    users_loop[user_id] = True
    link = get_link(message.text) 
    userbot = None
    msg = None
    try:
        join = await subscribe(_, message)
        if join == 1:
            users_loop[user_id] = False
            return

        msg = await message.reply("Processing...")

        # First check if we need a session - private channels require it
        if 't.me/c/' in link or 't.me/b/' in link or 't.me/+' in link:
            data = await db.get_data(user_id)
            if not data or not data.get("session"):
                users_loop[user_id] = False
                await msg.edit_text("You need to login first. Use /login command to set up your session.")
                return
                
            # We need a userbot session for private channels
            session = data.get("session")
            try:
                device = 'Vivo Y20'
                userbot = Client(
                    ":userbot:", 
                    api_id=API_ID, 
                    api_hash=API_HASH, 
                    device_model=device, 
                    session_string=session,
                    # Add improved connection settings
                    flood_sleep_threshold=SECONDS,
                    retry_delay=1,
                    max_retries=5
                )
                await userbot.start()                
            except Exception as e:
                users_loop[user_id] = False
                return await msg.edit_text(f"Login expired. Please /login again... Error: {str(e)}")

        # Handle different link types with proper rate limiting
        try:
            # For invite links
            if 't.me/+' in link:
                if not userbot:
                    await msg.edit_text("You need to login first. Use /login command.")
                    users_loop[user_id] = False
                    return
                    
                # Invite links need different handling
                @retry_with_backoff(max_retries=3)
                async def join_with_retry():
                    return await userbot_join(userbot, link)
                
                # Create a unique connection ID for join operations
                connection_id = f"{userbot.session_name}_join"
                
                # Use ConnectionManager to handle rate limiting for joins
                q = await ConnectionManager.with_connection_lock(
                    connection_id,
                    join_with_retry()
                )
                await msg.edit_text(q)
                
            # For private channels
            elif 't.me/c/' in link or 't.me/b/' in link:
                if not userbot:
                    await msg.edit_text("You need to login first. Use /login command for private channels.")
                    users_loop[user_id] = False
                    return
                    
                # Create a unique connection ID for private channels
                connection_id = f"{userbot.session_name}_{link.split('/')[-2]}"
                
                # Use ConnectionManager to handle rate limiting
                await ConnectionManager.with_connection_lock(
                    connection_id,
                    safe_execute(process_and_upload_link, userbot, user_id, msg.id, link, 0, message)
                )
                await set_interval(user_id, interval_minutes=5)
                
            # For public channels
            elif 't.me/' in link:
                # Public channels don't necessarily need a userbot session
                if not userbot:
                    # For public channels, we can use the bot directly in some cases
                    await msg.edit_text("Processing public channel content...")
                    await safe_execute(process_and_upload_link, None, user_id, msg.id, link, 0, message)
                else:
                    # If we have a userbot, use it with rate limiting
                    connection_id = f"{userbot.session_name}_public"
                    await ConnectionManager.with_connection_lock(
                        connection_id,
                        safe_execute(process_and_upload_link, userbot, user_id, msg.id, link, 0, message)
                    )
                await set_interval(user_id, interval_minutes=5)
            else:
                await msg.edit_text("Invalid link format.")
        except Exception as e:
            await msg.edit_text(f"Link: `{link}`\n\n**Error:** {str(e)}")

    except FloodWait as fw:
        wait_time = fw.value if hasattr(fw, 'value') else fw.x
        await msg.edit_text(f'Rate limited by Telegram. Waiting for {wait_time} seconds.')
        # Add additional buffer time to avoid immediate rate limit
        await asyncio.sleep(wait_time + 5)
        if msg:
            await msg.edit_text("Retrying after rate limit cooldown...")
            try:
                if 't.me/c/' in link or 't.me/b/' in link:
                    if not userbot:
                        await msg.edit_text("Session expired during retry. Please /login again.")
                    else:
                        # Get a fresh connection ID to avoid hitting the same rate limit
                        connection_id = f"{userbot.session_name}_{link.split('/')[-2]}_retry"
                        
                        # Use ConnectionManager for retry with increased delays
                        await ConnectionManager.with_connection_lock(
                            connection_id,
                            safe_execute(process_and_upload_link, userbot, user_id, msg.id, link, 0, message)
                        )
            except Exception as e:
                await msg.edit_text(f"Retry failed: {str(e)}")

    except ConnectionError as e:
        if msg:
            await msg.edit_text(f"Connection error: {str(e)}. Please try again later.")
    except Timeout as e:
        if msg:
            await msg.edit_text(f"Request timed out: {str(e)}. Please try again later.")
    except RequestException as e:
        if msg:
            await msg.edit_text(f"Network error: {str(e)}. Please try again later.")
    except UserNotParticipant:
        if msg:
            await msg.edit_text("You need to join the required channel first.")
    except Exception as e:
        if msg:
            await msg.edit_text(f"Link: `{link}`\n\n**Error:** {str(e)}")
    finally:
        if userbot and userbot.is_connected:  
            await userbot.stop()
        users_loop[user_id] = False




@app.on_message(filters.command("batch") & filters.private)
@retry_with_backoff(max_retries=3, initial_delay=1.0, max_delay=SECONDS)
async def batch_link(_, message):
    from crushe.core.error_handler import ConnectionManager, retry_with_backoff, safe_execute
    
    user_id = message.chat.id

    if users_loop.get(user_id, False):  
        await app.send_message(
            message.chat.id,
            "You already have a batch process running. Please wait for it to complete before starting a new one."
        )
        return

    freecheck = await chk_user(message, user_id)
    if freecheck == 1 and FREEMIUM_LIMIT == 0 and user_id not in OWNER_ID:
        await message.reply("Freemium service is currently not available. Upgrade to premium for access.")
        return

    toker = await is_user_verified(user_id)
    if toker:
        max_batch_size = (FREEMIUM_LIMIT + 1)
        freecheck = 0  
    else:
        freecheck = await chk_user(message, user_id)
        if freecheck == 1:
            max_batch_size = FREEMIUM_LIMIT  
        else:
            max_batch_size = PREMIUM_LIMIT

    attempts = 0
    while attempts < 3:
        start = await app.ask(message.chat.id, text="Please send the start link.")
        start_id = start.text.strip()
        s = start_id.split("/")[-1]  
        try:
            cs = int(s)  
            break  
        except ValueError:
            attempts += 1
            if attempts == 3:
                await app.send_message(message.chat.id, "You have exceeded the maximum number of attempts. Please try again later.")
                return
            await app.send_message(message.chat.id, "Invalid link. Please send again ...")

    attempts = 0
    while attempts < 3:
        num_messages = await app.ask(message.chat.id, text="How many messages do you want to process?")
        try:
            cl = int(num_messages.text.strip())  
            if cl <= 0 or cl > max_batch_size:
                raise ValueError(f"Number of messages must be between 1 and {max_batch_size}.")
            break  
        except ValueError as e:
            attempts += 1
            if attempts == 3:
                await app.send_message(message.chat.id, "You have exceeded the maximum number of attempts. Please try again later.")
                return
            await app.send_message(message.chat.id, f"Invalid number: {e}. Please enter a valid number again ...")

    can_proceed, response_message = await check_interval(user_id, freecheck)
    if not can_proceed:
        await message.reply(response_message)
        return

    join_button = InlineKeyboardButton("Join Channel", url="https://t.me/+3bMBj190KOc3YzNk")
    keyboard = InlineKeyboardMarkup([[join_button]])

    pin_msg = await app.send_message(
        user_id,
        f"⚡\n__Processing: 0/{cl}__\n\nBatch process started",
        reply_markup=keyboard
    )
    try:
        await pin_msg.pin()
    except Exception as e:
        await pin_msg.pin(both_sides=True)
    
    batch_mode[user_id] = True
    users_loop[user_id] = True
    userbot = None
    
    try:
        # First check if we need a session
        needs_session = 't.me/c/' in start_id or 't.me/b/' in start_id
        
        # Initialize userbot if needed
        if needs_session:
            # Initialize userbot once for the entire batch process
            data = await db.get_data(user_id)
            if data and data.get("session"):
                session = data.get("session")
                try:
                    device = 'Vivo Y20'
                    userbot = Client(
                        ":userbot:",
                        api_id=API_ID,
                        api_hash=API_HASH,
                        device_model=device,
                        session_string=session,
                        # Add improved connection settings
                        flood_sleep_threshold=SECONDS,
                        retry_delay=1,
                        max_retries=5
                    )
                    await userbot.start()
                except Exception as e:
                    users_loop[user_id] = False
                    batch_mode[user_id] = False
                    await app.send_message(message.chat.id, f"Login expired. Please /login again... Error: {str(e)}")
                    return
            else:
                users_loop[user_id] = False
                batch_mode[user_id] = False
                await app.send_message(message.chat.id, "Login in bot first using /login...")
                return
                
        # Create a unique batch ID for rate limiting
        batch_id = f"batch_{user_id}_{int(time.time())}"
        processed_count = 0
        error_count = 0
        
        # Process links in sequential order with rate limiting
        for i in range(cs, cs + cl):
            if user_id not in users_loop or not users_loop[user_id]:
                await app.send_message(message.chat.id, "Batch process was canceled.")
                break
                
            try:
                # Construct the link
                x = start_id.split('/')
                y = x[:-1]
                result = '/'.join(y)
                url = f"{result}/{i}"
                link = get_link(url)
                
                # Apply rate limiting between requests
                if processed_count > 0:
                    # Add delay between requests (increases as the batch progresses)
                    delay = min(3 + processed_count * 0.1, 10)  # Slowly increase delay, max 10 seconds
                    await asyncio.sleep(delay)
                
                # Show processing message
                msg = await app.send_message(message.chat.id, f"Processing message {i} by Crushe...")
                
                # Process the link with error handling
                if 't.me/c/' in link or 't.me/b/' in link:
                    # Private channels need a userbot session
                    if not userbot:
                        await msg.edit_text("Session required for private channels. Use /login.")
                        continue
                        
                    # Create connection ID for rate limiting
                    connection_id = f"{userbot.session_name}_{link.split('/')[-2]}"
                    
                    # Use ConnectionManager's rate limiting through safe_execute
                    await ConnectionManager.with_connection_lock(
                        connection_id,
                        safe_execute(get_msg, userbot, user_id, msg.id, link, 0, message)
                    )
                else:
                    # Public channels don't necessarily need a userbot
                    if not userbot:
                        # Handle public channels without userbot
                        await safe_execute(get_msg, None, user_id, msg.id, link, 0, message)
                    else:
                        # Use userbot with rate limiting if available
                        connection_id = f"{userbot.session_name}_public"
                        await ConnectionManager.with_connection_lock(
                            connection_id,
                            safe_execute(get_msg, userbot, user_id, msg.id, link, 0, message)
                        )
                
                processed_count += 1
                
                # Update progress
                await pin_msg.edit_text(
                    f"⚡\n__Processing: {i - cs + 1}/{cl}__\n\nBatch process in progress",
                    reply_markup=keyboard
                )
                
                # If FloodWait has occurred multiple times, add a longer cooldown
                if error_count > 3 and error_count % 3 == 0:
                    await app.send_message(message.chat.id, f"Adding a cooldown period of 30 seconds to avoid rate limits...")
                    await asyncio.sleep(30)
                    error_count = 0
                    
            except FloodWait as fw:
                # Handle FloodWait
                wait_time = fw.value if hasattr(fw, 'value') else fw.x
                await app.send_message(
                    message.chat.id,
                    f"Rate limited by Telegram. Waiting for {wait_time} seconds before continuing..."
                )
                await asyncio.sleep(wait_time + 5)  # Add 5 seconds as buffer
                
            except Exception as e:
                error_count += 1
                await app.send_message(message.chat.id, f"Error processing link {url}: {str(e)}")
                # Add a short cooldown after errors
                await asyncio.sleep(5)
                continue

        # Set longer interval for freemium users
        await set_interval(user_id, interval_minutes=20)
        
        # Send completion message
        if processed_count > 0:
            await app.send_message(message.chat.id, f"Batch completed successfully by Crushe! Processed {processed_count} messages. 🎉")
            await pin_msg.edit_text(
                f"Batch completed for {processed_count} messages ⚡\n\n****",
                reply_markup=keyboard
            )
        else:
            await app.send_message(message.chat.id, "No messages were processed. Please check the links and try again.")
            
    except FloodWait as fw:
        wait_time = fw.value if hasattr(fw, 'value') else fw.x
        await app.send_message(
            message.chat.id,
            f"Try again after {wait_time} seconds due to floodwait from Telegram."
        )
    except ConnectionError as e:
        await app.send_message(message.chat.id, f"Connection error: {str(e)}. Please try again later.")
    except Timeout as e:
        await app.send_message(message.chat.id, f"Request timed out: {str(e)}. Please try again later.")
    except RequestException as e:
        await app.send_message(message.chat.id, f"Network error: {str(e)}. Please try again later.")
    except Exception as e:
        await app.send_message(message.chat.id, f"Error: {str(e)}")
    finally:
        # Clean up
        if userbot and userbot.is_connected:
            await userbot.stop()
        users_loop.pop(user_id, None)
        batch_mode.pop(user_id, None)


@app.on_message(filters.command("cancel"))
async def stop_batch(_, message):
    user_id = message.chat.id
    if user_id in users_loop and users_loop[user_id]:
        users_loop[user_id] = False  
        await app.send_message(
            message.chat.id, 
            "Batch processing has been stopped successfully. You can start a new batch now if you want."
        )
    elif user_id in users_loop and not users_loop[user_id]:
        await app.send_message(
            message.chat.id, 
            "The batch process was already stopped. No active batch to cancel."
        )
    else:
        await app.send_message(
            message.chat.id, 
            "No active batch processing is running to cancel."
        )


# --- Helper and Utility Functions ---

async def check_interval(user_id, freecheck):
    if freecheck != 1 or await is_user_verified(user_id):  
        return True, None

    now = datetime.now()

    if user_id in interval_set:
        cooldown_end = interval_set[user_id]
        if now < cooldown_end:
            remaining_time = (cooldown_end - now).seconds // 60
            return False, f"Please wait {remaining_time} minute(s) before sending another link. Alternatively, purchase premium for instant access.\n\n> Hey 👋 You can use /token to use the bot free for 3 hours without any time limit."
        else:
            del interval_set[user_id]  

    return True, None

async def set_interval(user_id, interval_minutes=5):
    now = datetime.now()
    interval_set[user_id] = now + timedelta(minutes=interval_minutes)

async def generate_random_name(length=8):
    return ''.join(random.choices(string.ascii_lowercase, k=length))
