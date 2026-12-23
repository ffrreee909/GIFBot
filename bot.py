import asyncio
import os
import subprocess
import sys
from getpass import getpass
from pathlib import Path
from tempfile import TemporaryDirectory

from imageio_ffmpeg import get_ffmpeg_exe
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, ReplyKeyboardMarkup
from telegram.error import InvalidToken, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

from rate_limit import RateLimit

SECONDS = 10
LIMIT = 20 * 1024**2
MAX_CONVERSIONS = 2
request_limit = RateLimit(per_user=4, total=30)
active_users = set()
jobs = {}
control_limit = RateLimit(per_user=6, total=60)
START_BUTTON = "▶️ Старт"
STOP_BUTTON = "⏹ Стоп"
CONTROL_KEYBOARD = ReplyKeyboardMarkup([[START_BUTTON, STOP_BUTTON]], resize_keyboard=True, is_persistent=True)
GIF_KEYBOARD = InlineKeyboardMarkup([[InlineKeyboardButton("⬇️ Скачать в .gif", callback_data="download_gif")]])
HELP = (f"Пришли видео, видеосообщение или видеофайл до 20 МБ. "
        f"Сделаю GIF без звука из первых {SECONDS} секунд. Под анимацией будет кнопка скачивания .gif.")


def conversion_command(source, target):
    return [
        get_ffmpeg_exe(), "-nostdin", "-v", "error", "-y",
        "-protocol_whitelist", "file", "-format_whitelist",
        "mov,matroska,webm,avi,mpeg,mpegts,flv", "-threads", "2",
        "-i", str(source), "-map", "0:v:0", "-an", "-map_metadata", "-1",
        "-t", str(SECONDS), "-vf",
        "fps=15,scale='min(640,iw)':'min(640,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
        "-c:v", "libx264", "-threads", "2", "-preset", "veryfast",
        "-crf", "23", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        str(target)
    ]


def verify_animation(target):
    with target.open("rb") as output:
        header = output.read(4096)
    if len(header) < 100 or b"avc1" not in header:
        raise ValueError("Нет видео")


def convert(source, target):
    subprocess.run(conversion_command(source, target), check=True, timeout=90, stderr=subprocess.PIPE)
    verify_animation(target)


async def run_conversion(command):
    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        if await asyncio.wait_for(process.wait(), timeout=90) != 0:
            raise ValueError("Не удалось преобразовать видео")
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


async def convert_async(source, target):
    await run_conversion(conversion_command(source, target))
    verify_animation(target)


async def convert_gif(source, target):
    for size, fps in ((640, 15), (400, 12)):
        filter_graph = (f"fps={fps},scale='min({size},iw)':'min({size},ih)':"
                        "force_original_aspect_ratio=decrease,setsar=1,split[a][b];"
                        "[a]palettegen=max_colors=256[p];[b][p]paletteuse=dither=bayer")
        await run_conversion([
            get_ffmpeg_exe(), "-nostdin", "-v", "error", "-y", "-threads", "2",
            "-protocol_whitelist", "file", "-format_whitelist", "mov",
            "-i", str(source), "-an", "-map_metadata", "-1", "-t", str(SECONDS),
            "-filter_complex_threads", "1", "-filter_complex", filter_graph,
            "-loop", "0", str(target),
        ])
        with target.open("rb") as file:
            if file.read(6) not in (b"GIF87a", b"GIF89a"):
                raise ValueError("Не удалось создать GIF")
        if target.stat().st_size <= LIMIT:
            return
    raise ValueError("GIF слишком большой")


async def start(update, context):
    context.user_data['paused'] = False
    if not control_limit.allow(update.effective_user.id):
        return
    text = 'Бот активен.' if update.effective_message.text == START_BUTTON else HELP
    await update.effective_message.reply_text(text, reply_markup=CONTROL_KEYBOARD)


async def stop(update, context):
    context.user_data['paused'] = True
    task = jobs.get(update.effective_user.id)
    if task is not None and not task.done():
        task.cancel()
    if not control_limit.allow(update.effective_user.id):
        return
    await update.effective_message.reply_text(
        'Бот на паузе. Нажми «Старт», чтобы продолжить.', reply_markup=CONTROL_KEYBOARD)


async def handle(update, context):
    msg = update.effective_message
    user = update.effective_user
    if not user or user.is_bot or not request_limit.allow(user.id):
        return
    if context.user_data.get('paused'):
        await msg.reply_text('Бот на паузе. Нажми «Старт».', reply_markup=CONTROL_KEYBOARD)
        return
    media = msg.video or msg.video_note
    if not media and msg.document and not msg.animation:
        doc = msg.document
        if (doc.mime_type or "").startswith("video/") or Path(doc.file_name or "").suffix.lower() in (
                ".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"):
            media = doc
    if not media:
        await msg.reply_text(HELP, reply_markup=CONTROL_KEYBOARD)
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
    start_job(update, context, send_animation(msg, media, context.bot.token))


def start_job(update, context, operation):
    user_id = update.effective_user.id
    active_users.add(user_id)
    task = context.application.create_task(operation, update=update)
    jobs[user_id] = task

    def release(done):
        if jobs.get(user_id) is done:
            jobs.pop(user_id, None)
            active_users.discard(user_id)

    task.add_done_callback(release)


async def download_gif(update, context):
    query = update.callback_query
    user = update.effective_user
    msg = query.message
    if not user or user.is_bot or not msg or not getattr(msg, "animation", None) or msg.chat.type != "private":
        await query.answer("Анимация недоступна.")
        return
    if context.user_data.get('paused'):
        await query.answer("Бот на паузе. Нажми «Старт».")
        return
    if user.id in active_users or len(active_users) >= MAX_CONVERSIONS:
        await query.answer("Подожди, пока завершится обработка.")
        return
    if not request_limit.allow(user.id):
        await query.answer("Слишком много запросов. Попробуй чуть позже.")
        return
    await query.answer("Готовлю файл .gif…")
    start_job(update, context, send_gif_document(msg))


async def send_gif_document(msg):
    try:
        with TemporaryDirectory() as folder:
            source = Path(folder) / "animation.mp4"
            target = Path(folder) / "animation.gif"
            remote = await msg.animation.get_file()
            await remote.download_to_drive(custom_path=source, read_timeout=90)
            if source.stat().st_size > LIMIT:
                raise ValueError("Анимация слишком большая")
            await convert_gif(source, target)
            with target.open("rb") as document:
                await msg.reply_document(InputFile(document, filename="animation.gif"),
                                         disable_content_type_detection=True, read_timeout=90, write_timeout=90)
    except (TelegramError, OSError, ValueError, TimeoutError):
        await msg.reply_text("Не удалось подготовить файл .gif. Попробуй нажать кнопку ещё раз.")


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
            await convert_async(source, target)
            duration = getattr(media, "duration", None)
            caption = f"Первые {SECONDS} секунд" if duration and duration > SECONDS else None
            if duration is None:
                caption = f"GIF с начала видео, до {SECONDS} секунд"
            stage = "отправка анимации"
            with target.open("rb") as animation:
                await msg.reply_animation(InputFile(animation, filename="animation.mp4"), caption=caption,
                                          reply_markup=GIF_KEYBOARD, read_timeout=90, write_timeout=90)
    except TelegramError as exc:
        details = str(exc).replace(token, "[скрыто]")
        with (Path(__file__).resolve().parent / "transfer-error.log").open("a", encoding="utf-8") as log:
            print(f"{stage} | {type(exc).__name__} | {details}", file=log)
        await status.edit_text(f"Ошибка Telegram на этапе «{stage}».")
    except (OSError, ValueError, TimeoutError, subprocess.SubprocessError):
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
        private = filters.ChatType.PRIVATE
        app.add_handler(CommandHandler("start", start, filters=private))
        app.add_handler(CommandHandler("stop", stop, filters=private))
        app.add_handler(MessageHandler(private & filters.Text([START_BUTTON]), start))
        app.add_handler(MessageHandler(private & filters.Text([STOP_BUTTON]), stop))
        app.add_handler(CallbackQueryHandler(download_gif, pattern=r"^download_gif$"))
        app.add_handler(MessageHandler(private, handle))
        print("Подключаюсь к Telegram. Для остановки нажми Ctrl+C.")
        app.run_polling(allowed_updates=["message", "callback_query"], bootstrap_retries=0)
    except InvalidToken:
        sys.exit("Проверь токен от @BotFather.")
    except TelegramError:
        sys.exit("Ошибка подключения к Telegram. Проверь интернет и повтори запуск.")
