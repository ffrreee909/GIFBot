import subprocess
from bot import *

with TemporaryDirectory() as d:
    src, dst = Path(d)/"in.mp4", Path(d)/"out.mp4"
    subprocess.run([get_ffmpeg_exe(), "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=s=720x960:r=15:d=12", "-f", "lavfi", "-i",
                    "sine=duration=12", "-preset", "ultrafast", str(src)], check=True)
    convert(src, dst)
    info = subprocess.run([get_ffmpeg_exe(), "-i", str(dst)], capture_output=True).stderr
    assert all(x in info for x in (b"00:00:10.00", b"480x640", b"h264", b"15 fps")), info
    assert b"Audio:" not in info
    print("OK")
