"""Caption fonts ship with the repo, are redistributable, and are what the templates ask for."""

import glob
import os
import re
import shutil
import subprocess

import pytest
from PIL import ImageFont

from src.yt_clipping.supoclip.caption_templates import get_all_templates
from src.yt_clipping.supoclip.subtitles import AssSubtitleBuilder

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONTS = os.path.join(REPO, "data", "fonts")
SHIPPED = sorted(p for p in glob.glob(os.path.join(FONTS, "*.ttf")) if not p.endswith("THEBOLDFONT.ttf"))


def names_of(path):
    """Every name libass can match a style's Fontname against: family, file stem."""
    family, _style = ImageFont.truetype(path, 12).getname()
    return {family, os.path.splitext(os.path.basename(path))[0]}


def test_fonts_are_shipped():
    assert len(SHIPPED) >= 20


def test_every_template_font_is_shipped():
    available = set().union(*(names_of(p) for p in SHIPPED))
    missing = {name: t["font_family"] for name, t in get_all_templates().items() if t["font_family"] not in available}
    assert not missing, f"templates use fonts that are not in data/fonts: {missing}"


def test_every_shipped_font_is_open_font_licensed_and_credited():
    ttlib = pytest.importorskip("fontTools.ttLib")
    credits = open(os.path.join(FONTS, "FONTS.md"), encoding="utf-8").read()
    assert os.path.isfile(os.path.join(FONTS, "OFL.txt"))
    for path in SHIPPED:
        table = ttlib.TTFont(path, lazy=True)["name"]
        licence = str(table.getName(13, 3, 1, 0x409) or table.getName(13, 1, 0, 0) or "")
        assert "Open Font License" in licence, os.path.basename(path)
        assert f"`{os.path.basename(path)}`" in credits, os.path.basename(path)


def test_the_unlicensed_font_is_never_tracked():
    ignored = subprocess.run(["git", "check-ignore", "-q", "data/fonts/THEBOLDFONT.ttf"], cwd=REPO)
    if ignored.returncode == 128:
        pytest.skip("not a git checkout")
    assert ignored.returncode == 0


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_libass_selects_the_shipped_font(tmp_path):
    words = [{"word": "Hello", "start": 0.0, "end": 0.5}, {"word": "world", "start": 0.5, "end": 1.0}]
    ass = AssSubtitleBuilder.generate_ass(words, template_name="default", video_width=720, video_height=1280,
                                           hook_title="Hook")
    (tmp_path / "c.ass").write_text(ass, encoding="utf-8")
    shutil.copytree(FONTS, tmp_path / "fonts")
    run = subprocess.run(
        ["ffmpeg", "-v", "verbose", "-y", "-f", "lavfi", "-i", "color=c=black:s=720x1280:d=1",
         "-vf", "subtitles=c.ass:fontsdir=fonts", "-frames:v", "1", "out.png"],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    assert run.returncode == 0, run.stderr[-800:]
    picks = re.findall(r"fontselect: \(([^,]+), [^)]*\) -> ([^,\s]+)", run.stderr)
    assert picks, "libass did not report its font choice"
    assert all(chosen.startswith(wanted.replace(" ", "")) for wanted, chosen in picks), picks


def test_renderer_caption_cta_and_podcast_fonts_are_shipped():
    # `yt-clip clip` / `run` / `podcast` captions name system fonts nowhere:
    # Impact and Arial are not on Linux, so captions changed look per machine.
    from src.yt_clipping.podcast.config import PodcastLayoutConfig
    from src.yt_clipping.rendering.captions import SubtitleGenerator
    from src.yt_clipping.rendering.cta_overlay import CTAConfig, CTAOverlayEngine

    available = set().union(*(names_of(p) for p in SHIPPED))
    used = {p["font_name"] for p in SubtitleGenerator.STYLE_PRESETS.values()}
    used.add(CTAConfig().font_name)
    used.add(PodcastLayoutConfig().font_name)
    used.update(spec["font_name"] for spec in CTAOverlayEngine.STYLE_SPECS.values())
    assert used <= available, sorted(used - available)


def test_renderer_passes_the_fonts_folder_to_libass():
    from src.yt_clipping.contracts.models import RenderProfile
    from src.yt_clipping.rendering.renderer import FFmpegRenderer

    vf = FFmpegRenderer().build_filtergraph(RenderProfile(layout_mode="blur_background"), subtitle_ass_path="s.ass")
    assert ":fontsdir='" in vf
    assert "data/fonts" in vf.replace("\\", "/")
