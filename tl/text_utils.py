import re

_IMAGE_DATA_URI_PATTERN = r"data:image/[a-z0-9.+-]+;base64,[a-z0-9+/_-]+={0,2}"
_WRAPPED_IMAGE_DATA_URI_RE = re.compile(
    rf"!?\[[^\]\r\n]*\]\(\s*{_IMAGE_DATA_URI_PATTERN}\s*\)"
    rf"|\[\s*{_IMAGE_DATA_URI_PATTERN}\s*\]",
    re.IGNORECASE,
)
_IMAGE_DATA_URI_RE = re.compile(_IMAGE_DATA_URI_PATTERN, re.IGNORECASE)


def strip_inline_data_images(text: str) -> str:
    """移除文本中的图片 data URI 及其常见 Markdown 包裹。"""
    if not _IMAGE_DATA_URI_RE.search(text):
        return text

    cleaned = _WRAPPED_IMAGE_DATA_URI_RE.sub("", text)
    cleaned = _IMAGE_DATA_URI_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n\s*\n+", "\n", cleaned)
    return cleaned.strip(" \t\n\r-—:：")
