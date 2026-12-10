from io import BytesIO

from PIL import Image, ImageDraw

from tl.help_renderer import render_local_pillow, render_text


def test_help_displays_configured_generation_timeout_in_text_and_png(
    tmp_path, monkeypatch
):
    data = {"total_timeout": 37}
    label = "生成时限: 37秒"
    assert label in render_text(data)

    labels = []
    draw_text = ImageDraw.ImageDraw.text

    def capture_text(draw, xy, text, **kwargs):
        labels.append(text)
        return draw_text(draw, xy, text, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture_text)
    image = render_local_pillow(tmp_path, {}, data)
    with Image.open(BytesIO(image)) as png:
        assert png.format == "PNG"
        png.verify()
    assert label in labels
