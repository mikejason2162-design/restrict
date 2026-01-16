import asyncio
import io
import os
import json
import zipfile
import tempfile
import shutil
import hashlib
from datetime import datetime
from telethon import TelegramClient
from telethon.tl.types import MessageMediaDocument

try:
    from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup, KeyboardButtonRequestChat, ReplyKeyboardRemove
    from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes, MessageHandler, filters
except ImportError:
    print("Error: Install python-telegram-bot library")
    print("Run: pip install python-telegram-bot")
    exit(1)

try:
    import py7zr
    HAS_7Z_SUPPORT = True
except ImportError:
    HAS_7Z_SUPPORT = False
    print("⚠️ py7zr not installed. Install with: pip install py7zr")

API_ID = 14189195
API_HASH = "62dc7fdfa467ec25fbb1fd59ccee3013"
BOT_TOKEN = "8378853411:AAGYczHrihV3x58VgVLy_uGbcUwV6Km7vMs"

CACHE_DIR = os.environ.get('CACHE_DIR', '/data/cache')
DATA_DIR = os.environ.get('DATA_DIR', '/data')
MAX_CACHE_SIZE_GB = float(os.environ.get('MAX_CACHE_SIZE_GB', '5'))
MAX_FILES_PER_SOURCE = int(os.environ.get('MAX_FILES_PER_SOURCE', '50'))
SYNC_INTERVAL_MINUTES = int(os.environ.get('SYNC_INTERVAL_MINUTES', '10'))

os.makedirs(CACHE_DIR, exist_ok=True)
os.makedirs(DATA_DIR, exist_ok=True)

def get_session_path():
    data_session = os.path.join(DATA_DIR, 'user_session')
    if os.path.exists(data_session + '.session'):
        print(f"✅ Found session in {DATA_DIR}/")
        return data_session, True
    
    app_session = '/app/user_session'
    if os.path.exists(app_session + '.session'):
        shutil.copy(app_session + '.session', data_session + '.session')
        print(f"📦 Copied session from /app/ to {DATA_DIR}/")
        return data_session, True
    
    local_session = 'user_session'
    if os.path.exists(local_session + '.session'):
        print(f"✅ Found local session")
        return local_session, True
    
    return data_session, False

SESSION_PATH, SESSION_EXISTS = get_session_path()
print(f"📂 Session path: {SESSION_PATH}")

if not SESSION_EXISTS:
    print("\n" + "=" * 60)
    print("❌ ERROR: No session file found!")
    print("=" * 60)
    print("\nThe bot requires a pre-authenticated Telethon session.")
    print("\nTo fix this:")
    print("1. Run the bot LOCALLY first to create user_session.session")
    print("2. Upload user_session.session to your GitHub repo")
    print("3. Redeploy on Railway")
    print("\nExpected locations checked:")
    print(f"  - {DATA_DIR}/user_session.session (Railway volume)")
    print(f"  - /app/user_session.session (from repo)")
    print(f"  - ./user_session.session (local)")
    print("=" * 60 + "\n")
    
    if os.environ.get('RAILWAY_ENVIRONMENT'):
        print("🚫 Cannot prompt for phone on Railway. Exiting.")
        exit(1)

user_client = TelegramClient(SESSION_PATH, API_ID, API_HASH)

added_sources = {}
user_states = {}
file_cache = {}
download_queue = asyncio.Queue()
is_syncing = False
sync_stats = {'last_sync': None, 'files_cached': 0, 'total_size': 0}


def load_data():
    global added_sources, file_cache
    sources_file = os.path.join(DATA_DIR, 'sources.json')
    cache_file = os.path.join(DATA_DIR, 'cache_index.json')
    
    if os.path.exists(sources_file):
        try:
            with open(sources_file, 'r') as f:
                added_sources = {int(k): v for k, v in json.load(f).items()}
            print(f"📂 Loaded {len(added_sources)} sources")
        except:
            added_sources = {}
    
    if os.path.exists(cache_file):
        try:
            with open(cache_file, 'r') as f:
                file_cache = json.load(f)
            print(f"📦 Loaded cache index with {len(file_cache)} files")
        except:
            file_cache = {}


def save_data():
    sources_file = os.path.join(DATA_DIR, 'sources.json')
    cache_file = os.path.join(DATA_DIR, 'cache_index.json')
    
    try:
        with open(sources_file, 'w') as f:
            json.dump(added_sources, f)
    except Exception as e:
        print(f"Error saving sources: {e}")
    
    try:
        with open(cache_file, 'w') as f:
            json.dump(file_cache, f)
    except Exception as e:
        print(f"Error saving cache index: {e}")


def get_cache_key(chat_id, message_id):
    return f"{chat_id}_{message_id}"


def get_cache_path(cache_key, filename):
    safe_name = "".join(c if c.isalnum() or c in '.-_' else '_' for c in filename)
    return os.path.join(CACHE_DIR, f"{cache_key}_{safe_name}")


def get_cache_size_gb():
    total = 0
    for f in os.listdir(CACHE_DIR):
        fp = os.path.join(CACHE_DIR, f)
        if os.path.isfile(fp):
            total += os.path.getsize(fp)
    return total / (1024 ** 3)


def cleanup_old_cache():
    if get_cache_size_gb() < MAX_CACHE_SIZE_GB:
        return
    
    print("🧹 Cleaning up old cache files...")
    files_with_time = []
    for f in os.listdir(CACHE_DIR):
        fp = os.path.join(CACHE_DIR, f)
        if os.path.isfile(fp):
            files_with_time.append((fp, os.path.getmtime(fp)))
    
    files_with_time.sort(key=lambda x: x[1])
    
    for fp, _ in files_with_time:
        if get_cache_size_gb() < MAX_CACHE_SIZE_GB * 0.8:
            break
        try:
            cache_key = os.path.basename(fp).rsplit('_', 1)[0]
            if cache_key in file_cache:
                del file_cache[cache_key]
            os.remove(fp)
            print(f"  Removed: {os.path.basename(fp)}")
        except:
            pass
    
    save_data()


def is_file_cached(chat_id, message_id):
    cache_key = get_cache_key(chat_id, message_id)
    if cache_key not in file_cache:
        return False
    cache_info = file_cache[cache_key]
    return os.path.exists(cache_info.get('path', ''))


def get_cached_file(chat_id, message_id):
    cache_key = get_cache_key(chat_id, message_id)
    if cache_key not in file_cache:
        return None
    cache_info = file_cache[cache_key]
    path = cache_info.get('path', '')
    if os.path.exists(path):
        return path
    return None


def get_file_name(message):
    if message.media and isinstance(message.media, MessageMediaDocument):
        for attr in message.media.document.attributes:
            if hasattr(attr, 'file_name'):
                return attr.file_name
    return None


def get_file_size(message):
    if message.media and isinstance(message.media, MessageMediaDocument):
        return message.media.document.size
    return 0


def format_size(size_bytes):
    for unit in ['B', 'KB', 'MB', 'GB']:
        if size_bytes < 1024:
            return f"{size_bytes:.1f} {unit}"
        size_bytes /= 1024
    return f"{size_bytes:.1f} TB"


def is_zip_file(filename):
    return filename.lower().endswith('.zip')


def is_7z_file(filename):
    return filename.lower().endswith('.7z')


def is_archive_file(filename):
    return is_zip_file(filename) or is_7z_file(filename)


def get_archive_type(filename):
    if is_zip_file(filename):
        return "zip"
    elif is_7z_file(filename):
        return "7z"
    return None


async def download_to_cache(chat_id, message, filename):
    cache_key = get_cache_key(chat_id, message.id)
    cache_path = get_cache_path(cache_key, filename)
    
    if os.path.exists(cache_path):
        return cache_path
    
    cleanup_old_cache()
    
    try:
        await user_client.download_media(message, file=cache_path)
        
        file_cache[cache_key] = {
            'path': cache_path,
            'name': filename,
            'size': get_file_size(message),
            'chat_id': chat_id,
            'message_id': message.id,
            'cached_at': datetime.now().isoformat()
        }
        save_data()
        return cache_path
    except Exception as e:
        print(f"Error caching file {filename}: {e}")
        return None


async def get_last_files(source_chat, count, include_cache_status=True):
    files = []
    async for message in user_client.iter_messages(source_chat, limit=500):
        if message.media and isinstance(message.media, MessageMediaDocument):
            file_name = get_file_name(message)
            if file_name:
                cached = is_file_cached(source_chat, message.id)
                files.append({
                    'id': message.id,
                    'name': file_name,
                    'size': get_file_size(message),
                    'message': message,
                    'cached': cached,
                    'chat_id': source_chat
                })
                if len(files) >= count:
                    break
    return files


async def background_sync_task():
    global is_syncing, sync_stats
    
    while True:
        try:
            await asyncio.sleep(SYNC_INTERVAL_MINUTES * 60)
            
            if not added_sources:
                continue
            
            is_syncing = True
            print(f"\n🔄 Background sync started at {datetime.now().strftime('%H:%M:%S')}")
            
            total_new = 0
            for chat_id, info in list(added_sources.items()):
                try:
                    print(f"  📥 Syncing: {info.get('name', chat_id)}")
                    files = await get_last_files(chat_id, MAX_FILES_PER_SOURCE, include_cache_status=False)
                    
                    for file_info in files:
                        if not is_file_cached(chat_id, file_info['id']):
                            path = await download_to_cache(chat_id, file_info['message'], file_info['name'])
                            if path:
                                total_new += 1
                                print(f"    ✅ Cached: {file_info['name']}")
                        
                        await asyncio.sleep(1)
                    
                except Exception as e:
                    print(f"  ❌ Error syncing {info.get('name', chat_id)}: {e}")
                
                await asyncio.sleep(2)
            
            sync_stats['last_sync'] = datetime.now().isoformat()
            sync_stats['files_cached'] = len(file_cache)
            sync_stats['total_size'] = get_cache_size_gb()
            
            print(f"✅ Sync complete. {total_new} new files cached. Total: {len(file_cache)} files ({sync_stats['total_size']:.2f} GB)")
            is_syncing = False
            
        except Exception as e:
            print(f"❌ Background sync error: {e}")
            is_syncing = False


async def initial_sync():
    global is_syncing, sync_stats
    
    if not added_sources:
        print("📭 No sources to sync")
        return
    
    is_syncing = True
    print(f"\n🚀 Initial sync started...")
    
    total_new = 0
    for chat_id, info in list(added_sources.items()):
        try:
            print(f"  📥 Syncing: {info.get('name', chat_id)}")
            files = await get_last_files(chat_id, MAX_FILES_PER_SOURCE, include_cache_status=False)
            
            for file_info in files:
                if not is_file_cached(chat_id, file_info['id']):
                    path = await download_to_cache(chat_id, file_info['message'], file_info['name'])
                    if path:
                        total_new += 1
                        print(f"    ✅ Cached: {file_info['name']}")
                
                await asyncio.sleep(0.5)
            
        except Exception as e:
            print(f"  ❌ Error syncing {info.get('name', chat_id)}: {e}")
        
        await asyncio.sleep(1)
    
    sync_stats['last_sync'] = datetime.now().isoformat()
    sync_stats['files_cached'] = len(file_cache)
    sync_stats['total_size'] = get_cache_size_gb()
    
    print(f"✅ Initial sync complete. {total_new} new files cached. Total: {len(file_cache)} files ({sync_stats['total_size']:.2f} GB)")
    is_syncing = False


async def download_file_to_memory(message, chat_id=None):
    if chat_id:
        cached_path = get_cached_file(chat_id, message.id)
        if cached_path:
            print(f"  📦 Using cached file")
            buffer = io.BytesIO()
            with open(cached_path, 'rb') as f:
                buffer.write(f.read())
            buffer.seek(0)
            return buffer
    
    buffer = io.BytesIO()
    await user_client.download_media(message, file=buffer)
    buffer.seek(0)
    return buffer


def extract_and_rezip(input_buffer, old_password, new_password, new_name):
    temp_dir = tempfile.mkdtemp()
    try:
        input_path = os.path.join(temp_dir, "input.zip")
        with open(input_path, 'wb') as f:
            f.write(input_buffer.read())
        
        extract_dir = os.path.join(temp_dir, "extracted")
        os.makedirs(extract_dir)
        
        with zipfile.ZipFile(input_path, 'r') as zf:
            pwd = old_password.encode() if old_password else None
            zf.extractall(extract_dir, pwd=pwd)
        
        root_items = os.listdir(extract_dir)
        if len(root_items) == 1:
            single_item_path = os.path.join(extract_dir, root_items[0])
            if os.path.isdir(single_item_path):
                extract_dir = single_item_path
        
        output_buffer = io.BytesIO()
        with zipfile.ZipFile(output_buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
            for root, dirs, files in os.walk(extract_dir):
                for file in files:
                    file_path = os.path.join(root, file)
                    arc_name = os.path.relpath(file_path, extract_dir)
                    zf.write(file_path, arc_name)
        
        output_buffer.seek(0)
        return output_buffer, ".zip"
    finally:
        shutil.rmtree(temp_dir)


def extract_and_re7z(input_buffer, old_password, new_password, new_name):
    if not HAS_7Z_SUPPORT:
        raise ImportError("py7zr not installed")
    
    temp_dir = tempfile.mkdtemp()
    try:
        input_path = os.path.join(temp_dir, "input.7z")
        with open(input_path, 'wb') as f:
            f.write(input_buffer.read())
        
        extract_dir = os.path.join(temp_dir, "extracted")
        os.makedirs(extract_dir)
        
        with py7zr.SevenZipFile(input_path, mode='r', password=old_password) as archive:
            archive.extractall(path=extract_dir)
        
        root_items = os.listdir(extract_dir)
        if len(root_items) == 1:
            single_item_path = os.path.join(extract_dir, root_items[0])
            if os.path.isdir(single_item_path):
                extract_dir = single_item_path
        
        output_path = os.path.join(temp_dir, "output.7z")
        with py7zr.SevenZipFile(output_path, mode='w', password=new_password) as archive:
            for root, dirs, files in os.walk(extract_dir):
                for file in files:
                    file_path = os.path.join(root, file)
                    arc_name = os.path.relpath(file_path, extract_dir)
                    archive.write(file_path, arc_name)
        
        output_buffer = io.BytesIO()
        with open(output_path, 'rb') as f:
            output_buffer.write(f.read())
        output_buffer.seek(0)
        return output_buffer, ".7z"
    finally:
        shutil.rmtree(temp_dir)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_chat.id
    user_states[user_id] = {'state': 'idle'}
    
    keyboard = ReplyKeyboardMarkup(
        [[KeyboardButton("📥 GET"), KeyboardButton("➕ ADD SOURCE")],
         [KeyboardButton("📊 STATUS"), KeyboardButton("🔄 SYNC NOW")]],
        resize_keyboard=True
    )
    
    source_count = len(added_sources)
    cached_count = len(file_cache)
    cache_size = get_cache_size_gb()
    
    await update.message.reply_text(
        f"🤖 **Forward Bot**\n\n"
        f"I can help you get files from restricted groups.\n\n"
        f"📁 **Sources:** {source_count}\n"
        f"📦 **Cached files:** {cached_count}\n"
        f"💾 **Cache size:** {cache_size:.2f} GB\n\n"
        f"• Tap **ADD SOURCE** to add groups/channels\n"
        f"• Tap **GET** to fetch files (instant if cached!)\n"
        f"• Tap **STATUS** for cache details\n"
        f"• Tap **SYNC NOW** to force sync",
        reply_markup=keyboard,
        parse_mode='Markdown'
    )


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = update.effective_chat.id
    await query.answer()
    
    if query.data.startswith('source_'):
        chat_id = int(query.data.replace('source_', ''))
        info = added_sources.get(chat_id, {})
        user_states[user_id] = {
            'state': 'waiting_count',
            'selected_source': chat_id,
            'source_name': info.get('name', 'Unknown')
        }
        
        await query.edit_message_text(
            f"📁 **Source:** {info.get('name', 'Unknown')}\n\n"
            "📊 **How many recent files do you want to see?**\n\n"
            "Send a number (e.g., `5` to see last 5 files)",
            parse_mode='Markdown'
        )
    
    elif query.data == 'main_menu':
        keyboard = ReplyKeyboardMarkup(
            [[KeyboardButton("📥 GET"), KeyboardButton("➕ ADD SOURCE")],
             [KeyboardButton("📊 STATUS"), KeyboardButton("🔄 SYNC NOW")]],
            resize_keyboard=True
        )
        source_count = len(added_sources)
        await query.edit_message_text(
            f"🏠 **Main Menu**\n\n📁 Sources: {source_count}",
            parse_mode='Markdown'
        )
        await context.bot.send_message(
            user_id,
            "👇 Use buttons below:",
            reply_markup=keyboard
        )
    
    elif query.data.startswith('file_'):
        parts = query.data.split('_')
        file_idx = int(parts[1])
        
        files = user_states[user_id].get('files', [])
        if file_idx < len(files):
            user_states[user_id]['selected_files'] = [files[file_idx]]
            user_states[user_id]['current_file_index'] = 0
            await ask_file_options(update, context, user_id)


async def handle_chat_shared(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_chat.id
    
    if update.message.chat_shared:
        chat_id = update.message.chat_shared.chat_id
        
        await update.message.reply_text("🔄 **Processing...**", reply_markup=ReplyKeyboardRemove(), parse_mode='Markdown')
        
        try:
            entity = await user_client.get_entity(chat_id)
            title = getattr(entity, 'title', 'Unknown')
            is_channel = getattr(entity, 'broadcast', False)
            chat_type = "Channel" if is_channel else "Group"
            
            added_sources[chat_id] = {'name': title, 'type': chat_type}
            save_data()
            
            await update.message.reply_text(
                f"✅ **Source Added!**\n\n"
                f"{'📢' if is_channel else '👥'} **{chat_type}**\n"
                f"📍 **Name:** {title}\n"
                f"🆔 **ID:** `{chat_id}`\n\n"
                f"📁 **Total sources:** {len(added_sources)}\n\n"
                "🔄 Files will be pre-downloaded in background.\n"
                "Select another or tap **Done**.",
                parse_mode='Markdown'
            )
            
            asyncio.create_task(sync_single_source(chat_id, title))
            
        except Exception as e:
            added_sources[chat_id] = {'name': f'Chat {chat_id}', 'type': 'Unknown'}
            save_data()
            await update.message.reply_text(
                f"⚠️ **Added with limited info**\n\n"
                f"🆔 **ID:** `{chat_id}`\n\n"
                f"📁 **Total sources:** {len(added_sources)}\n\n"
                "Select another or tap **Done**.",
                parse_mode='Markdown'
            )


async def sync_single_source(chat_id, name):
    print(f"🔄 Quick sync for: {name}")
    try:
        files = await get_last_files(chat_id, MAX_FILES_PER_SOURCE, include_cache_status=False)
        for file_info in files[:10]:
            if not is_file_cached(chat_id, file_info['id']):
                await download_to_cache(chat_id, file_info['message'], file_info['name'])
                await asyncio.sleep(0.5)
        print(f"✅ Quick sync done for: {name}")
    except Exception as e:
        print(f"❌ Quick sync error for {name}: {e}")


async def show_main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = ReplyKeyboardMarkup(
        [[KeyboardButton("📥 GET"), KeyboardButton("➕ ADD SOURCE")],
         [KeyboardButton("📊 STATUS"), KeyboardButton("🔄 SYNC NOW")]],
        resize_keyboard=True
    )
    source_count = len(added_sources)
    await update.message.reply_text(
        f"🏠 **Main Menu**\n\n📁 Sources: {source_count}",
        reply_markup=keyboard,
        parse_mode='Markdown'
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_chat.id
    text = update.message.text
    
    if text == "📊 STATUS":
        cache_size = get_cache_size_gb()
        last_sync = sync_stats.get('last_sync', 'Never')
        if last_sync != 'Never':
            last_sync = datetime.fromisoformat(last_sync).strftime('%Y-%m-%d %H:%M:%S')
        
        status_msg = f"📊 **Cache Status**\n\n"
        status_msg += f"📁 **Sources:** {len(added_sources)}\n"
        status_msg += f"📦 **Cached files:** {len(file_cache)}\n"
        status_msg += f"💾 **Cache size:** {cache_size:.2f} GB / {MAX_CACHE_SIZE_GB} GB\n"
        status_msg += f"🔄 **Syncing:** {'Yes' if is_syncing else 'No'}\n"
        status_msg += f"⏰ **Last sync:** {last_sync}\n"
        status_msg += f"⏱️ **Sync interval:** {SYNC_INTERVAL_MINUTES} min\n\n"
        
        if added_sources:
            status_msg += "**Sources:**\n"
            for chat_id, info in added_sources.items():
                cached_count = sum(1 for k, v in file_cache.items() if v.get('chat_id') == chat_id)
                status_msg += f"• {info.get('name', chat_id)}: {cached_count} cached\n"
        
        await update.message.reply_text(status_msg, parse_mode='Markdown')
        return
    
    if text == "🔄 SYNC NOW":
        if is_syncing:
            await update.message.reply_text("⏳ **Sync already in progress...**", parse_mode='Markdown')
            return
        
        await update.message.reply_text("🔄 **Starting sync...**", parse_mode='Markdown')
        asyncio.create_task(initial_sync())
        return
    
    if text == "📥 GET":
        if not added_sources:
            await update.message.reply_text(
                "❌ **No sources added!**\n\n"
                "Please tap **➕ ADD SOURCE** first to add groups/channels.",
                parse_mode='Markdown'
            )
            return
        
        keyboard = []
        source_list = []
        for chat_id, info in added_sources.items():
            cached_count = sum(1 for k, v in file_cache.items() if v.get('chat_id') == chat_id)
            btn_text = f"[{info['type']}] {info['name']} ({cached_count}📦)"
            keyboard.append([KeyboardButton(btn_text)])
            source_list.append((btn_text, chat_id))
        keyboard.append([KeyboardButton("🏠 Back")])
        
        user_states[user_id] = {
            'state': 'selecting_source',
            'source_map': {item[0]: item[1] for item in source_list}
        }
        
        await update.message.reply_text(
            "📁 **Select a source to fetch from:**\n\n(📦 = cached files)",
            reply_markup=ReplyKeyboardMarkup(keyboard, resize_keyboard=True),
            parse_mode='Markdown'
        )
        return
    
    if text == "➕ ADD SOURCE":
        request_group = KeyboardButton(
            "👥 Select Group",
            request_chat=KeyboardButtonRequestChat(request_id=1, chat_is_channel=False)
        )
        request_channel = KeyboardButton(
            "📢 Select Channel", 
            request_chat=KeyboardButtonRequestChat(request_id=2, chat_is_channel=True)
        )
        keyboard = ReplyKeyboardMarkup(
            [[request_group], [request_channel], [KeyboardButton("✅ Done")]],
            resize_keyboard=True,
            one_time_keyboard=False
        )
        
        source_list = ""
        if added_sources:
            source_list = "📁 **Current sources:**\n"
            for chat_id, info in added_sources.items():
                source_list += f"• [{info['type']}] {info['name']}\n"
            source_list += "\n"
        
        await update.message.reply_text(
            f"{source_list}➕ **Add a source**\n\n"
            "Tap a button below to open Telegram's picker:\n"
            "• **Select Group** - to add a group\n"
            "• **Select Channel** - to add a channel\n\n"
            "Tap **Done** when finished.",
            reply_markup=keyboard,
            parse_mode='Markdown'
        )
        return
    
    if text == "✅ Done":
        await show_main_menu(update, context)
        await update.message.reply_text(
            f"✅ **Done!** You have {len(added_sources)} source(s).\n\n"
            "🔄 Files are being pre-downloaded in background.",
            parse_mode='Markdown'
        )
        return
    
    if text == "🏠 Back":
        user_states[user_id] = {'state': 'idle'}
        await show_main_menu(update, context)
        return
    
    if text in ['👥 Select Group', '📢 Select Channel']:
        return
    
    state = user_states.get(user_id, {}).get('state', 'idle')
    
    if state == 'selecting_source':
        source_map = user_states[user_id].get('source_map', {})
        if text in source_map:
            chat_id = source_map[text]
            info = added_sources.get(chat_id, {})
            user_states[user_id] = {
                'state': 'waiting_count',
                'selected_source': chat_id,
                'source_name': info.get('name', 'Unknown')
            }
            
            await update.message.reply_text(
                f"📁 **Source:** {info.get('name', 'Unknown')}\n\n"
                "📊 **How many recent files do you want to see?**\n\n"
                "Send a number (e.g., `5` to see last 5 files)",
                reply_markup=ReplyKeyboardMarkup([[KeyboardButton("🏠 Back")]], resize_keyboard=True),
                parse_mode='Markdown'
            )
            return
    
    if state == 'waiting_count':
        try:
            count = int(text)
            if count < 1 or count > 50:
                await update.message.reply_text("❌ Please enter a number between 1 and 50")
                return
            
            source_chat = user_states[user_id].get('selected_source')
            source_name = user_states[user_id].get('source_name', 'Unknown')
            
            await update.message.reply_text(f"⏳ Fetching files from **{source_name}**...", parse_mode='Markdown')
            
            files = await get_last_files(source_chat, count)
            
            if not files:
                keyboard = ReplyKeyboardMarkup(
                    [[KeyboardButton("📥 GET"), KeyboardButton("➕ ADD SOURCE")],
                     [KeyboardButton("📊 STATUS"), KeyboardButton("🔄 SYNC NOW")]],
                    resize_keyboard=True
                )
                await update.message.reply_text(
                    "❌ No files found in this group",
                    reply_markup=keyboard
                )
                user_states[user_id] = {'state': 'idle'}
                return
            
            user_states[user_id] = {
                'state': 'selecting_files',
                'files': files,
                'selected_source': source_chat,
                'source_name': source_name
            }
            
            file_list = f"📁 **Last {len(files)} files from {source_name}:**\n\n"
            for i, f in enumerate(files, 1):
                size_str = format_size(f['size'])
                cached_icon = "📦" if f.get('cached') else "☁️"
                file_list += f"`{i}.` {cached_icon} {f['name']} ({size_str})\n"
            
            file_list += "\n📦 = Cached (instant) | ☁️ = Download needed\n\n"
            file_list += "**Select files to download:**\n"
            file_list += "• Send numbers separated by comma: `1,3,5`\n"
            file_list += "• Or send `all` to get all files"
            
            await update.message.reply_text(file_list, parse_mode='Markdown')
            
        except ValueError:
            await update.message.reply_text("❌ Please send a valid number")
    
    elif state == 'selecting_files':
        files = user_states[user_id].get('files', [])
        
        if text.lower() == 'all':
            selected_indices = list(range(len(files)))
        else:
            try:
                selected_indices = [int(x.strip()) - 1 for x in text.split(',')]
                for idx in selected_indices:
                    if idx < 0 or idx >= len(files):
                        await update.message.reply_text(f"❌ Invalid selection. Choose from 1 to {len(files)}")
                        return
            except ValueError:
                await update.message.reply_text("❌ Please send valid numbers separated by commas")
                return
        
        selected_files = [files[i] for i in selected_indices]
        user_states[user_id]['selected_files'] = selected_files
        user_states[user_id]['current_file_index'] = 0
        user_states[user_id]['state'] = 'asking_options'
        
        await ask_file_options(update, context, user_id)
    
    elif state == 'asking_options':
        selected = user_states[user_id].get('selected_files', [])
        idx = user_states[user_id].get('current_file_index', 0)
        
        if idx >= len(selected):
            user_states[user_id] = {'state': 'idle'}
            return
        
        current_file = selected[idx]
        
        if text == '1':
            await process_file(update, context, user_id, current_file, None, None, None)
        elif text == '2':
            user_states[user_id]['state'] = 'waiting_new_name'
            await update.message.reply_text(f"✏️ Send new filename for `{current_file['name']}`:", parse_mode='Markdown')
        elif text == '3':
            if is_archive_file(current_file['name']):
                user_states[user_id]['state'] = 'waiting_old_password'
                archive_type = get_archive_type(current_file['name']).upper()
                await update.message.reply_text(
                    f"🔐 **Password change**\n\n"
                    f"Send the **current password** of the {archive_type} file\n"
                    "(or send `none` if there's no password):",
                    parse_mode='Markdown'
                )
            else:
                await update.message.reply_text("❌ Password change only works for ZIP/7Z files. Choose 1 or 2.")
        elif text == '4':
            if is_archive_file(current_file['name']):
                user_states[user_id]['state'] = 'waiting_new_name_for_both'
                await update.message.reply_text(f"✏️ Send new filename for `{current_file['name']}`:", parse_mode='Markdown')
            else:
                await update.message.reply_text("❌ Password change only works for ZIP/7Z files. Choose 1 or 2.")
    
    elif state == 'waiting_new_name':
        new_name = text.strip()
        selected = user_states[user_id].get('selected_files', [])
        idx = user_states[user_id].get('current_file_index', 0)
        current_file = selected[idx]
        await process_file(update, context, user_id, current_file, new_name, None, None)
    
    elif state == 'waiting_new_name_for_both':
        user_states[user_id]['new_name'] = text.strip()
        user_states[user_id]['state'] = 'waiting_old_password'
        selected = user_states[user_id].get('selected_files', [])
        idx = user_states[user_id].get('current_file_index', 0)
        current_file = selected[idx]
        archive_type = get_archive_type(current_file['name']).upper()
        await update.message.reply_text(
            f"🔐 **Password change**\n\n"
            f"Send the **current password** of the {archive_type} file\n"
            "(or send `none` if there's no password):",
            parse_mode='Markdown'
        )
    
    elif state == 'waiting_old_password':
        old_pwd = None if text.lower() == 'none' else text
        user_states[user_id]['old_password'] = old_pwd
        user_states[user_id]['state'] = 'waiting_new_password'
        selected = user_states[user_id].get('selected_files', [])
        idx = user_states[user_id].get('current_file_index', 0)
        current_file = selected[idx]
        archive_type = get_archive_type(current_file['name']).upper()
        await update.message.reply_text(
            f"🔑 Send the **new password** for the {archive_type} file\n"
            "(or send `none` for no password):",
            parse_mode='Markdown'
        )
    
    elif state == 'waiting_new_password':
        new_pwd = None if text.lower() == 'none' else text
        selected = user_states[user_id].get('selected_files', [])
        idx = user_states[user_id].get('current_file_index', 0)
        current_file = selected[idx]
        new_name = user_states[user_id].get('new_name')
        old_pwd = user_states[user_id].get('old_password')
        await process_file(update, context, user_id, current_file, new_name, old_pwd, new_pwd)


async def ask_file_options(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id):
    selected = user_states[user_id].get('selected_files', [])
    idx = user_states[user_id].get('current_file_index', 0)
    
    if idx >= len(selected):
        keyboard = ReplyKeyboardMarkup(
            [[KeyboardButton("📥 GET"), KeyboardButton("➕ ADD SOURCE")],
             [KeyboardButton("📊 STATUS"), KeyboardButton("🔄 SYNC NOW")]],
            resize_keyboard=True
        )
        if hasattr(update, 'callback_query') and update.callback_query:
            await update.callback_query.edit_message_text(
                "✅ **All files processed!**",
                parse_mode='Markdown'
            )
            await context.bot.send_message(user_id, "👇 What next?", reply_markup=keyboard)
        else:
            await update.message.reply_text(
                "✅ **All files processed!**",
                reply_markup=keyboard,
                parse_mode='Markdown'
            )
        user_states[user_id] = {'state': 'idle'}
        return
    
    current_file = selected[idx]
    is_archive = is_archive_file(current_file['name'])
    archive_type = get_archive_type(current_file['name'])
    cached_status = "📦 **CACHED** (instant send)" if current_file.get('cached') else "☁️ Download needed"
    
    options = f"📄 **File {idx + 1}/{len(selected)}:**\n"
    options += f"`{current_file['name']}`\n"
    size_str = format_size(current_file['size'])
    options += f"📦 Size: {size_str}\n"
    options += f"💾 Status: {cached_status}\n"
    if archive_type == "zip":
        options += "🔒 Type: ZIP Archive\n"
    elif archive_type == "7z":
        options += "🔒 Type: 7Z Archive\n"
    options += "\n**What would you like to do?**\n\n"
    options += "`1.` Skip (download as-is)\n"
    options += "`2.` Rename\n"
    options += "`3.` Change Password" + (" 🔒" if is_archive else " ❌ (ZIP/7Z only)") + "\n"
    options += "`4.` Rename + Change Password" + (" 🔒" if is_archive else " ❌ (ZIP/7Z only)") + "\n"
    options += "\nSend the number of your choice:"
    
    user_states[user_id]['state'] = 'asking_options'
    
    if hasattr(update, 'callback_query') and update.callback_query:
        await update.callback_query.edit_message_text(options, parse_mode='Markdown')
    else:
        await update.message.reply_text(options, parse_mode='Markdown')


async def process_file(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id, file_info, new_name, old_password, new_password):
    try:
        chat_id = file_info.get('chat_id')
        is_cached = file_info.get('cached', False)
        
        if is_cached:
            await update.message.reply_text(f"📦 **Using cached file:** `{file_info['name']}`", parse_mode='Markdown')
        else:
            await update.message.reply_text(f"⏳ Downloading `{file_info['name']}`...", parse_mode='Markdown')
        
        buffer = await download_file_to_memory(file_info['message'], chat_id)
        final_name = new_name if new_name else file_info['name']
        archive_type = get_archive_type(file_info['name'])
        
        if old_password is not None or new_password is not None:
            if archive_type == "zip":
                await update.message.reply_text("🔄 Processing ZIP file...", parse_mode='Markdown')
                try:
                    buffer, ext = extract_and_rezip(buffer, old_password, new_password, final_name)
                    if not final_name.lower().endswith('.zip'):
                        final_name += '.zip'
                except Exception as e:
                    await update.message.reply_text(f"❌ Error processing ZIP: {e}")
                    await move_to_next_file(update, context, user_id)
                    return
            elif archive_type == "7z":
                if not HAS_7Z_SUPPORT:
                    await update.message.reply_text("❌ py7zr not installed. Install with: `pip install py7zr`", parse_mode='Markdown')
                    await move_to_next_file(update, context, user_id)
                    return
                await update.message.reply_text("🔄 Processing 7Z file...", parse_mode='Markdown')
                try:
                    buffer, ext = extract_and_re7z(buffer, old_password, new_password, final_name)
                    if not final_name.lower().endswith('.7z'):
                        final_name += '.7z'
                except Exception as e:
                    await update.message.reply_text(f"❌ Error processing 7Z: {e}")
                    await move_to_next_file(update, context, user_id)
                    return
        
        await update.message.reply_text(f"⬆️ Sending `{final_name}`...", parse_mode='Markdown')
        
        buffer.seek(0)
        await context.bot.send_document(
            chat_id=user_id,
            document=buffer,
            filename=final_name,
            caption=f"✅ {final_name}"
        )
        
        await update.message.reply_text(f"✅ Done: `{final_name}`", parse_mode='Markdown')
        
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")
    
    await move_to_next_file(update, context, user_id)


async def move_to_next_file(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id):
    user_states[user_id]['current_file_index'] = user_states[user_id].get('current_file_index', 0) + 1
    user_states[user_id].pop('new_name', None)
    user_states[user_id].pop('old_password', None)
    await ask_file_options(update, context, user_id)


async def main():
    print("🔄 Starting Forward Bot with Pre-caching...")
    print("=" * 50)
    print(f"📂 Cache directory: {CACHE_DIR}")
    print(f"📂 Data directory: {DATA_DIR}")
    print(f"💾 Max cache size: {MAX_CACHE_SIZE_GB} GB")
    print(f"⏱️ Sync interval: {SYNC_INTERVAL_MINUTES} min")
    print("=" * 50)
    
    load_data()
    
    await user_client.start()
    me = await user_client.get_me()
    print(f"✅ User logged in: {me.first_name} (@{me.username})")
    
    app = Application.builder().token(BOT_TOKEN).build()
    
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CallbackQueryHandler(button_callback))
    app.add_handler(MessageHandler(filters.StatusUpdate.CHAT_SHARED, handle_chat_shared))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    
    await app.initialize()
    await app.start()
    await app.updater.start_polling()
    
    bot_info = await app.bot.get_me()
    print(f"✅ Bot started: @{bot_info.username}")
    
    asyncio.create_task(initial_sync())
    asyncio.create_task(background_sync_task())
    
    print("\n" + "=" * 50)
    print(f"🔗 Open bot: https://t.me/{bot_info.username}")
    print("🔄 Bot is running with background pre-caching...")
    print("=" * 50 + "\n")
    
    while True:
        await asyncio.sleep(1)


if __name__ == "__main__":
    asyncio.run(main())

