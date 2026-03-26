import os
import re
import json
import logging
import asyncio
import subprocess
from pathlib import Path
from datetime import datetime
from typing import Dict, Optional, List, Tuple
from urllib.parse import urlparse

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ConversationHandler, filters, ContextTypes
)
from telegram.constants import ChatAction
import yt_dlp

# ==================== КОНФИГУРАЦИЯ ====================
TOKEN = "8743881723:AAHiPmz_5mLj1wS78BKaE_WqokNjdyD2A0M"
ADMIN_IDS = []  # Оставь пустым, если не нужны админы

# Папки
BASE_DIR = Path(__file__).parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
THUMBNAILS_DIR = BASE_DIR / "thumbnails"
LOGS_DIR = BASE_DIR / "logs"
DATABASE_FILE = BASE_DIR / "database.json"

# Создаём папки
for dir_path in [DOWNLOADS_DIR, THUMBNAILS_DIR, LOGS_DIR]:
    dir_path.mkdir(exist_ok=True)

# Настройка логирования
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO,
    handlers=[
        logging.FileHandler(LOGS_DIR / "bot.log"),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# Состояния для разговоров
QUALITY_SELECTION, FORMAT_SELECTION, CUSTOM_OPTIONS = range(3)

# Доступные качества
QUALITIES = {
    '144': {'height': 144, 'name': '144p', 'emoji': '🎬'},
    '240': {'height': 240, 'name': '240p', 'emoji': '🎬'},
    '360': {'height': 360, 'name': '360p', 'emoji': '🎬'},
    '480': {'height': 480, 'name': '480p', 'emoji': '🎬'},
    '720': {'height': 720, 'name': '720p HD', 'emoji': '📺'},
    '1080': {'height': 1080, 'name': '1080p Full HD', 'emoji': '📺'},
    'best': {'height': None, 'name': 'Лучшее качество', 'emoji': '💎'},
    'audio': {'height': None, 'name': 'Только аудио', 'emoji': '🎵'}
}

# ==================== БАЗА ДАННЫХ ====================
class Database:
    def __init__(self, db_file: Path):
        self.db_file = db_file
        self.data = self._load()
    
    def _load(self) -> dict:
        if self.db_file.exists():
            try:
                with open(self.db_file, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except:
                return self._get_default()
        return self._get_default()
    
    def _get_default(self) -> dict:
        return {
            "users": {},
            "downloads": [],
            "stats": {
                "total": 0,
                "by_platform": {},
                "by_quality": {}
            },
            "settings": {
                "default_quality": "720",
                "auto_delete": True,
                "max_file_size": 2000
            }
        }
    
    def _save(self):
        with open(self.db_file, 'w', encoding='utf-8') as f:
            json.dump(self.data, f, indent=2, ensure_ascii=False)
    
    def add_user(self, user_id: int, username: str = None, first_name: str = None):
        uid = str(user_id)
        if uid not in self.data["users"]:
            self.data["users"][uid] = {
                "first_seen": datetime.now().isoformat(),
                "last_active": datetime.now().isoformat(),
                "username": username,
                "first_name": first_name,
                "downloads": 0,
                "preferences": {
                    "quality": "720",
                    "format": "mp4"
                }
            }
            self._save()
        else:
            self.data["users"][uid]["last_active"] = datetime.now().isoformat()
            if username:
                self.data["users"][uid]["username"] = username
            self._save()
    
    def add_download(self, user_id: int, url: str, platform: str, quality: str, 
                     duration: int, file_size: float, status: str):
        download = {
            "user_id": user_id,
            "url": url,
            "platform": platform,
            "quality": quality,
            "duration": duration,
            "file_size": file_size,
            "status": status,
            "timestamp": datetime.now().isoformat()
        }
        self.data["downloads"].append(download)
        
        # Обновляем статистику
        self.data["stats"]["total"] += 1
        
        if platform not in self.data["stats"]["by_platform"]:
            self.data["stats"]["by_platform"][platform] = 0
        self.data["stats"]["by_platform"][platform] += 1
        
        if quality not in self.data["stats"]["by_quality"]:
            self.data["stats"]["by_quality"][quality] = 0
        self.data["stats"]["by_quality"][quality] += 1
        
        # Обновляем пользователя
        uid = str(user_id)
        if uid in self.data["users"]:
            self.data["users"][uid]["downloads"] += 1
        
        self._save()
        return download
    
    def get_stats(self) -> dict:
        return {
            "total_users": len(self.data["users"]),
            "total_downloads": self.data["stats"]["total"],
            "top_platforms": sorted(
                self.data["stats"]["by_platform"].items(),
                key=lambda x: x[1], reverse=True
            )[:5],
            "top_qualities": sorted(
                self.data["stats"]["by_quality"].items(),
                key=lambda x: x[1], reverse=True
            )[:5]
        }
    
    def get_user_stats(self, user_id: int) -> dict:
        uid = str(user_id)
        if uid in self.data["users"]:
            user = self.data["users"][uid]
            return {
                "downloads": user["downloads"],
                "first_seen": user["first_seen"],
                "last_active": user["last_active"]
            }
        return None

db = Database(DATABASE_FILE)

# ==================== ЗАГРУЗЧИК ВИДЕО ====================
class VideoDownloader:
    def __init__(self):
        self.supported_platforms = {
            'youtube.com': 'YouTube',
            'youtu.be': 'YouTube',
            'tiktok.com': 'TikTok',
            'instagram.com': 'Instagram',
            'vimeo.com': 'Vimeo',
            'twitter.com': 'Twitter',
            'x.com': 'Twitter',
            'facebook.com': 'Facebook',
            'twitch.tv': 'Twitch'
        }
    
    def get_platform(self, url: str) -> str:
        for domain, platform in self.supported_platforms.items():
            if domain in url.lower():
                return platform
        return "Unknown"
    
    async def get_video_info(self, url: str) -> Optional[Dict]:
        """Получение информации о видео"""
        try:
            ydl_opts = {
                'quiet': True,
                'no_warnings': True,
                'extract_flat': False
            }
            
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                
                return {
                    'title': info.get('title', 'Unknown'),
                    'duration': info.get('duration', 0),
                    'uploader': info.get('uploader', 'Unknown'),
                    'uploader_url': info.get('uploader_url', ''),
                    'thumbnail': info.get('thumbnail', ''),
                    'views': info.get('view_count', 0),
                    'likes': info.get('like_count', 0),
                    'description': info.get('description', '')[:200],
                    'formats': info.get('formats', []),
                    'url': url
                }
        except Exception as e:
            logger.error(f"Error getting video info: {e}")
            return None
    
    async def download_video(self, url: str, quality: str = "720", 
                             progress_callback=None) -> Optional[Tuple[Path, Dict]]:
        """Скачивание видео с выбранным качеством"""
        try:
            if quality == "audio":
                return await self._download_audio(url, progress_callback)
            
            # Настройки для видео
            if quality == "best":
                format_spec = 'bestvideo+bestaudio/best'
            else:
                height = QUALITIES.get(quality, {}).get('height', 720)
                format_spec = f'bestvideo[height<={height}]+bestaudio/best[height<={height}]'
            
            ydl_opts = {
                'format': format_spec,
                'outtmpl': str(DOWNLOADS_DIR / '%(title)s_%(id)s.%(ext)s'),
                'merge_output_format': 'mp4',
                'quiet': True,
                'no_warnings': True,
                'ignoreerrors': True,
                'postprocessors': [{
                    'key': 'FFmpegVideoConvertor',
                    'preferedformat': 'mp4',
                }]
            }
            
            if progress_callback:
                ydl_opts['progress_hooks'] = [progress_callback]
            
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                filename = ydl.prepare_filename(info)
                
                # Ищем готовый файл
                video_file = self._find_file(info.get('id', ''))
                if video_file:
                    return video_file, info
                
                return None, None
                
        except Exception as e:
            logger.error(f"Download error: {e}")
            return None, None
    
    async def _download_audio(self, url: str, progress_callback=None) -> Optional[Tuple[Path, Dict]]:
        """Скачивание только аудио"""
        try:
            ydl_opts = {
                'format': 'bestaudio/best',
                'outtmpl': str(DOWNLOADS_DIR / '%(title)s_%(id)s.%(ext)s'),
                'quiet': True,
                'no_warnings': True,
                'postprocessors': [{
                    'key': 'FFmpegExtractAudio',
                    'preferredcodec': 'mp3',
                    'preferredquality': '192',
                }]
            }
            
            if progress_callback:
                ydl_opts['progress_hooks'] = [progress_callback]
            
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                filename = ydl.prepare_filename(info).replace('.webm', '.mp3').replace('.m4a', '.mp3')
                
                audio_file = Path(filename)
                if audio_file.exists():
                    return audio_file, info
                
                return None, None
                
        except Exception as e:
            logger.error(f"Audio download error: {e}")
            return None, None
    
    def _find_file(self, video_id: str) -> Optional[Path]:
        """Поиск скачанного файла"""
        for ext in ['.mp4', '.webm', '.mkv', '.mp3']:
            files = list(DOWNLOADS_DIR.glob(f"*{video_id}*{ext}"))
            if files:
                return files[0]
        return None

downloader = VideoDownloader()

# ==================== ОБРАБОТЧИКИ КОМАНД ====================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /start"""
    user = update.effective_user
    db.add_user(user.id, user.username, user.first_name)
    
    await update.message.reply_text(
        f"🎬 *Привет, {user.first_name}!*\n\n"
        f"Я *StiplerBot* - мощный загрузчик видео\n\n"
        f"✨ *Мои возможности:*\n"
        f"• Скачиваю видео *любой длительности*\n"
        f"• Поддерживаю *8+ платформ*\n"
        f"• Выбор *качества* до 1080p\n"
        f"• Скачивание *только аудио*\n"
        f"• Быстрая загрузка\n\n"
        f"📥 *Как пользоваться:*\n"
        f"Просто отправь мне ссылку на видео!\n\n"
        f"🔧 *Команды:*\n"
        f"/help - Помощь\n"
        f"/stats - Статистика\n"
        f"/settings - Настройки",
        parse_mode='Markdown'
    )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /help"""
    await update.message.reply_text(
        "📖 *Помощь по StiplerBot*\n\n"
        "🔗 *Поддерживаемые платформы:*\n"
        "• YouTube • TikTok • Instagram\n"
        "• Vimeo • Twitter/X • Facebook\n"
        "• Twitch • И другие\n\n"
        "🎯 *Как скачать видео:*\n"
        "1. Отправь ссылку\n"
        "2. Выбери качество (опционально)\n"
        "3. Жди загрузки\n"
        "4. Получи видео!\n\n"
        "⚙️ *Настройки:*\n"
        "/settings - Изменить настройки\n"
        "/quality - Выбрать качество по умолчанию\n\n"
        "📊 *Статистика:*\n"
        "/stats - Общая статистика\n"
        "/mystats - Моя статистика\n\n"
        "❓ *Вопросы:*\n"
        "Если бот не отвечает, проверь ссылку\n"
        "При ошибках попробуй позже",
        parse_mode='Markdown'
    )

async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /stats - общая статистика"""
    stats = db.get_stats()
    
    # Формируем топ платформ
    platforms_text = "\n".join([
        f"• {platform}: {count} загрузок"
        for platform, count in stats['top_platforms']
    ]) or "Нет данных"
    
    # Формируем топ качеств
    qualities_text = "\n".join([
        f"• {QUALITIES.get(q, {}).get('name', q)}: {count} загрузок"
        for q, count in stats['top_qualities']
    ]) or "Нет данных"
    
    await update.message.reply_text(
        f"📊 *Статистика StiplerBot*\n\n"
        f"👥 *Пользователей:* `{stats['total_users']}`\n"
        f"📥 *Всего загрузок:* `{stats['total_downloads']}`\n\n"
        f"🔥 *Топ платформ:*\n{platforms_text}\n\n"
        f"🎬 *Топ качеств:*\n{qualities_text}\n\n"
        f"🟢 *Статус:* Активен\n"
        f"🤖 *Версия:* 2.0",
        parse_mode='Markdown'
    )

async def my_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /mystats - личная статистика"""
    user_stats = db.get_user_stats(update.effective_user.id)
    
    if user_stats:
        first_seen = datetime.fromisoformat(user_stats['first_seen']).strftime('%d.%m.%Y')
        last_active = datetime.fromisoformat(user_stats['last_active']).strftime('%d.%m.%Y')
        
        await update.message.reply_text(
            f"📊 *Твоя статистика*\n\n"
            f"📥 *Загрузок:* `{user_stats['downloads']}`\n"
            f"📅 *Первый визит:* `{first_seen}`\n"
            f"🕐 *Последний раз:* `{last_active}`\n\n"
            f"✨ Спасибо, что пользуешься StiplerBot!",
            parse_mode='Markdown'
        )
    else:
        await update.message.reply_text(
            "📊 У тебя пока нет статистики.\n"
            "Начни скачивать видео, и данные появятся!"
        )

async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /settings - настройки"""
    keyboard = [
        [InlineKeyboardButton("🎬 Качество по умолчанию", callback_data="settings_quality")],
        [InlineKeyboardButton("🗑 Автоудаление файлов", callback_data="settings_autodelete")],
        [InlineKeyboardButton("📝 Формат вывода", callback_data="settings_format")],
        [InlineKeyboardButton("🔙 Назад", callback_data="settings_back")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_text(
        "⚙️ *Настройки StiplerBot*\n\n"
        "Выбери параметр для настройки:",
        parse_mode='Markdown',
        reply_markup=reply_markup
    )

async def quality_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /quality - выбор качества"""
    keyboard = []
    row = []
    
    for i, (q_id, q_data) in enumerate(QUALITIES.items()):
        row.append(InlineKeyboardButton(
            f"{q_data['emoji']} {q_data['name']}",
            callback_data=f"quality_{q_id}"
        ))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    
    if row:
        keyboard.append(row)
    
    keyboard.append([InlineKeyboardButton("🔙 Отмена", callback_data="cancel")])
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_text(
        "🎯 *Выбери качество для загрузки*\n\n"
        "Для следующей ссылки будет использовано это качество.\n"
        "Можно изменить в любой момент.",
        parse_mode='Markdown',
        reply_markup=reply_markup
    )
    
    return QUALITY_SELECTION

# ==================== ОБРАБОТЧИК СООБЩЕНИЙ ====================
async def handle_url(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка ссылок"""
    url = update.message.text.strip()
    user_id = update.effective_user.id
    
    # Проверяем URL
    if not (url.startswith('http://') or url.startswith('https://')):
        await update.message.reply_text(
            "❌ *Это не ссылка!*\n\n"
            "Отправь ссылку на видео, и я скачаю его.",
            parse_mode='Markdown'
        )
        return
    
    # Определяем платформу
    platform = downloader.get_platform(url)
    if platform == "Unknown":
        await update.message.reply_text(
            "⚠️ *Платформа не поддерживается*\n\n"
            "Список поддерживаемых платформ:\n"
            "YouTube, TikTok, Instagram, Vimeo,\n"
            "Twitter/X, Facebook, Twitch",
            parse_mode='Markdown'
        )
        return
    
    # Получаем качество из настроек пользователя
    quality = context.user_data.get('quality', '720')
    
    # Отправляем сообщение о начале
    msg = await update.message.reply_text(
        f"🔍 *Анализирую видео...*\n\n"
        f"📱 Платформа: `{platform}`\n"
        f"⚙️ Качество: `{QUALITIES.get(quality, {}).get('name', quality)}`",
        parse_mode='Markdown'
    )
    
    try:
        # Получаем информацию о видео
        info = await downloader.get_video_info(url)
        
        if not info:
            await msg.edit_text(
                "❌ *Не удалось получить информацию о видео*\n\n"
                "Проверь ссылку и попробуй снова.",
                parse_mode='Markdown'
            )
            return
        
        # Форматируем длительность
        duration = info['duration']
        duration_str = f"{duration // 60}:{duration % 60:02d}" if duration else "Неизвестно"
        
        # Обновляем сообщение
        await msg.edit_text(
            f"📥 *Начинаю загрузку*\n\n"
            f"📹 *Название:* `{info['title'][:50]}`\n"
            f"👤 *Автор:* `{info['uploader']}`\n"
            f"⏱ *Длительность:* `{duration_str}`\n"
            f"👁 *Просмотров:* `{info['views']:,}`\n"
            f"📱 *Платформа:* `{platform}`\n\n"
            f"⏳ Загружаю...",
            parse_mode='Markdown'
        )
        
        # Прогресс загрузки
        async def progress_hook(d):
            if d['status'] == 'downloading':
                try:
                    percent = d.get('_percent_str', '0%').strip()
                    speed = d.get('_speed_str', 'N/A')
                    await msg.edit_text(
                        f"📥 *Загрузка*\n\n"
                        f"📊 Прогресс: `{percent}`\n"
                        f"⚡ Скорость: `{speed}`\n\n"
                        f"🔄 Пожалуйста, подожди...",
                        parse_mode='Markdown'
                    )
                except:
                    pass
        
        # Скачиваем видео
        result = await downloader.download_video(url, quality, progress_hook)
        
        if not result or not result[0]:
            await msg.edit_text(
                "❌ *Ошибка загрузки*\n\n"
                "Не удалось скачать видео. Попробуй другое качество или ссылку.",
                parse_mode='Markdown'
            )
            return
        
        video_file, video_info = result
        file_size = video_file.stat().st_size / (1024 * 1024)
        
        # Обновляем сообщение
        await msg.edit_text(
            f"✅ *Видео загружено!*\n\n"
            f"💾 Размер: `{file_size:.1f} MB`\n"
            f"📤 Отправляю...",
            parse_mode='Markdown'
        )
        
        # Отправляем видео
        await update.message.reply_chat_action(ChatAction.UPLOAD_VIDEO)
        
        caption = (
            f"🎬 *{video_info['title'][:100]}*\n\n"
            f"👤 {video_info['uploader']}\n"
            f"⏱ {duration_str}\n"
            f"👁 {video_info['views']:,} просмотров\n"
            f"📱 {platform}\n\n"
            f"✨ *StiplerBot* - быстрая загрузка видео"
        )
        
        with open(video_file, 'rb') as f:
            await update.message.reply_video(
                video=f,
                caption=caption,
                parse_mode='Markdown',
                supports_streaming=True,
                timeout=300
            )
        
        # Сохраняем в базу данных
        db.add_download(
            user_id, url, platform, quality,
            duration, file_size, "success"
        )
        
        # Удаляем файл
        video_file.unlink()
        await msg.delete()
        
    except Exception as e:
        logger.error(f"Download error: {e}")
        await msg.edit_text(
            f"❌ *Ошибка загрузки*\n\n"
            f"Причина: `{str(e)[:100]}`\n\n"
            f"Попробуй другую ссылку или позже.",
            parse_mode='Markdown'
        )

# ==================== ОБРАБОТЧИК КНОПОК ====================
async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка нажатий на кнопки"""
    query = update.callback_query
    await query.answer()
    
    data = query.data
    
    if data.startswith("quality_"):
        quality = data.replace("quality_", "")
        context.user_data['quality'] = quality
        
        quality_name = QUALITIES.get(quality, {}).get('name', quality)
        await query.edit_message_text(
            f"✅ *Качество изменено!*\n\n"
            f"Теперь видео будут скачиваться в качестве:\n"
            f"`{quality_name}`\n\n"
            f"Отправь ссылку для загрузки.",
            parse_mode='Markdown'
        )
    
    elif data.startswith("settings_"):
        setting = data.replace("settings_", "")
        
        if setting == "quality":
            await quality_command(update, context)
        elif setting == "autodelete":
            await query.edit_message_text(
                "🗑 *Автоудаление файлов*\n\n"
                "Функция пока в разработке.\n"
                "Скоро появится!",
                parse_mode='Markdown'
            )
        elif setting == "format":
            await query.edit_message_text(
                "📝 *Формат вывода*\n\n"
                "Функция пока в разработке.\n"
                "Скоро появится!",
                parse_mode='Markdown'
            )
        elif setting == "back":
            await settings_command(update, context)
    
    elif data == "cancel":
        await query.edit_message_text(
            "❌ *Отменено*\n\n"
            "Отправь ссылку для загрузки.",
            parse_mode='Markdown'
        )
        return ConversationHandler.END
    
    return ConversationHandler.END

# ==================== ОБРАБОТЧИК ОШИБОК ====================
async def error_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Глобальный обработчик ошибок"""
    logger.error(f"Error: {context.error}")
    
    if update and update.effective_message:
        await update.effective_message.reply_text(
            "⚠️ *Произошла ошибка*\n\n"
            "Попробуй позже или отправь другую ссылку.\n"
            "Если ошибка повторяется, сообщи разработчику.",
            parse_mode='Markdown'
        )

# ==================== ЗАПУСК БОТА ====================
def main():
    """Запуск бота"""
    print("🚀 Запуск StiplerBot...")
    print(f"📁 Папка загрузок: {DOWNLOADS_DIR.absolute()}")
    print(f"🗄 База данных: {DATABASE_FILE.absolute()}")
    
    # Проверяем FFmpeg
    try:
        subprocess.run(['ffmpeg', '-version'], capture_output=True)
        print("✅ FFmpeg установлен")
    except:
        print("⚠️ FFmpeg не найден! Установи FFmpeg для работы бота")
    
    # Создаём приложение
    app = Application.builder().token(TOKEN).build()
    
    # Добавляем обработчики
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("stats", stats_command))
    app.add_handler(CommandHandler("mystats", my_stats))
    app.add_handler(CommandHandler("settings", settings_command))
    
    # Conversation для выбора качества
    conv_handler = ConversationHandler(
        entry_points=[CommandHandler("quality", quality_command)],
        states={
            QUALITY_SELECTION: [CallbackQueryHandler(button_callback, pattern="^quality_")],
        },
        fallbacks=[CallbackQueryHandler(button_callback, pattern="^cancel$")]
    )
    app.add_handler(conv_handler)
    
    # Обработчики сообщений и кнопок
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_url))
    app.add_handler(CallbackQueryHandler(button_callback))
    app.add_error_handler(error_handler)
    
    print("✅ Бот готов к работе!")
    print("🎬 StiplerBot активен")
    
    # Запускаем
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()