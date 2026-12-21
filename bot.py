import asyncio
import os
import subprocess
import sys
from getpass import getpass
from pathlib import Path
from tempfile import TemporaryDirectory

from imageio_ffmpeg import get_ffmpeg_exe
from telegram import InputFile
from telegram.error import InvalidToken, TelegramError
from telegram.ext import Application, MessageHandler, filters

from rate_limit import RateLimit

SECONDS = 10
LIMIT = 20 * 1024**2
MAX_CONVERSIONS = 2
request_limit = RateLimit(per_user=4, total=30)
active_users = set()
HELP = (f"Пришли видео, видеосообщение или видеофайл до 20 МБ. "
        f"Сделаю GIF без звука из первых {SECONDS} секунд.")


def convert(source, target):
    subprocess.run([
        get_ffmpeg_exe(), "-nostdin", "-v", "error", "-y",
        "-protocol_whitelist", "file", "-format_whitelist",
        "mov,matroska,webm,avi,mpeg,mpegts,flv", "-threads", "2",
        "-i", str(source), "-map", "0:v:0", "-an", "-map_metadata", "-1",
        "-t", str(SECONDS), "-vf",
        "fps=15,scale='min(640,iw)':'min(640,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
        "-c:v", "libx264", "-threads", "2", "-preset", "veryfast",
        "-crf", "23", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        str(target)
    ], check=True, timeout=90, stderr=subprocess.PIPE)
    with target.open("rb") as output:
        header = output.read(4096)
    if len(header) < 100 or b"avc1" not in header:
        raise ValueError("Нет видео")


async def handle(update, context):
    msg = update.effective_message
    user = update.effective_user
    if not user or user.is_bot or not request_limit.allow(user.id):
        return
    media = msg.video or msg.video_note
    if not media and msg.document and not msg.animation:
        doc = msg.document
        if (doc.mime_type or "").startswith("video/") or Path(doc.file_name or "").suffix.lower() in (
                ".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"):
            media = doc
    if not media:
        await msg.reply_text(HELP)
        return
    if (media.file_size or 0) > LIMIT:
        await msg.reply_text("Видео слишком большое. Пришли файл до 20 МБ.")
        return
    if user.id in active_users:
        await msg.reply_text("Предыдущее видео ещё обрабатывается.")
        return
    if len(active_users) >= MAX_CONVERSIONS:
        await msg.reply_text("Бот сейчас занят. Попробуй отправить видео чуть позже.")
        return
    active_users.add(user.id)
    context.application.create_task(process_video(msg, media, context.bot.token, user.id), update=update)


async def process_video(msg, media, token, user_id):
    try:
        await send_animation(msg, media, token)
    finally:
        active_users.discard(user_id)


async def send_animation(msg, media, token):
    status = await msg.reply_text("Делаю GIF…")
    stage = "скачивание видео"
    try:
        with TemporaryDirectory() as folder:
            source = Path(folder) / "input"
            target = Path(folder) / "gif.mp4"
            remote = await media.get_file()
            await remote.download_to_drive(custom_path=source, read_timeout=90)
            stage = "обработка видео"
            await asyncio.to_thread(convert, source, target)
            duration = getattr(media, "duration", None)
            caption = f"Первые {SECONDS} секунд" if duration and duration > SECONDS else None
            if duration is None:
                caption = f"GIF с начала видео, до {SECONDS} секунд"
            stage = "отправка анимации"
            with target.open("rb") as animation:
                await msg.reply_animation(InputFile(animation, filename="animation.mp4"), caption=caption, read_timeout=90, write_timeout=90)
    except TelegramError as exc:
        details = str(exc).replace(token, "[скрыто]")
        with (Path(__file__).resolve().parent / "transfer-error.log").open("a", encoding="utf-8") as log:
            print(f"{stage} | {type(exc).__name__} | {details}", file=log)
        await status.edit_text(f"Ошибка Telegram на этапе «{stage}».")
    except (OSError, ValueError, subprocess.SubprocessError):
        await status.edit_text("Не получилось обработать видео. Попробуй короткий ролик в MP4.")
    else:
        await status.delete()


if __name__ == "__main__":
    token = os.getenv("BOT_TOKEN")
    if not token and not sys.stdin.isatty():
        sys.exit("Set BOT_TOKEN in the service variables.")
    token = token or getpass("Вставь токен от @BotFather и нажми Enter (ввод скрыт): ").strip()
    try:
        app = Application.builder().token(token).build()
        app.add_handler(MessageHandler(filters.ChatType.PRIVATE, handle))
        print("Подключаюсь к Telegram. Для остановки нажми Ctrl+C.")
        app.run_polling(allowed_updates=["message"], bootstrap_retries=0)
    except InvalidToken:
        sys.exit("Проверь токен от @BotFather.")
    except TelegramError:
        sys.exit("Ошибка подключения к Telegram. Проверь интернет и повтори запуск.")
