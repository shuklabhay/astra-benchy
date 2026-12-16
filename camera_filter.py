import shutil
import subprocess


LENS_K1 = -0.34
LENS_K2 = 0.12

BAMBU_FILTER = (
    f"lenscorrection=k1={LENS_K1}:k2={LENS_K2}:i=bilinear,"
    "curves=r='0/0 .125/.18 .25/.32 .375/.44 .5/.55 .625/.66 .75/.77 .875/.87 1/.99':"
    "g='0/0 .125/.16 .25/.29 .375/.41 .5/.53 .625/.64 .75/.75 .875/.86 1/.98':"
    "b='0/0 .125/.26 .25/.40 .375/.52 .5/.63 .625/.73 .75/.83 .875/.92 1/1',"
    "colorchannelmixer=rr=.7245:rg=.2503:rb=.0252:gr=.0745:gg=.9003:gb=.0252:br=.0745:bg=.2503:bb=.6752"
)


def ffmpeg_path():
    return shutil.which("ffmpeg") or shutil.which("ffmpeg", path="/opt/homebrew/bin:/usr/local/bin") or "ffmpeg"


def preview(jpeg):
    try:
        result = subprocess.run([
            ffmpeg_path(), "-v", "error", "-f", "mjpeg", "-i", "pipe:0",
            "-vf", BAMBU_FILTER, "-frames:v", "1", "-q:v", "3", "-f", "mjpeg", "pipe:1"
        ], input=jpeg, capture_output=True, timeout=2, check=True)
        return result.stdout or jpeg
    except (OSError, subprocess.SubprocessError):
        return jpeg
