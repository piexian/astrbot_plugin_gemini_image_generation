import re

IMAGE_DATA_URI_PATTERN = (
    r"data:image/([a-z0-9.+-]+);base64,"
    r"([A-Za-z0-9+/_-]+"
    r"(?:\r?\n[A-Za-z0-9+/_-]+(?=\r?\n|$|=))*"
    r"(?:={1,2})?)"
)
IMAGE_DATA_URI_RE = re.compile(IMAGE_DATA_URI_PATTERN, re.IGNORECASE)
_WRAPPED_IMAGE_DATA_URI_PATTERN = (
    rf"!?\[[^\]\r\n]*\]\(\s*{IMAGE_DATA_URI_PATTERN}\s*\)"
    rf"|\[\s*{IMAGE_DATA_URI_PATTERN}\s*\]"
)
_IMAGE_DATA_URI_CLEANUP_RE = re.compile(
    rf"(?P<before>(?:\r?\n)*[ \t]*)"
    rf"(?:{_WRAPPED_IMAGE_DATA_URI_PATTERN}|{IMAGE_DATA_URI_PATTERN})"
    rf"(?P<after>[ \t]*(?:\r?\n)*)",
    re.IGNORECASE,
)


def strip_inline_data_images(text: str) -> str:
    """移除图片 data URI 及其常见 Markdown 包裹，仅整理紧邻的局部空白。"""
    if not IMAGE_DATA_URI_RE.search(text):
        return text

    def replace_match(match: re.Match[str]) -> str:
        if match.start() == 0 or match.end() == len(text):
            return ""

        before = match.group("before")
        after = match.group("after")
        if "\n" in before and "\n" in after:
            line_breaks = re.findall(r"\r?\n", before + after)
            return "".join(line_breaks[:2])
        if before and after and "\n" not in before and "\n" not in after:
            return " "
        return before + after

    cleaned = _IMAGE_DATA_URI_CLEANUP_RE.sub(replace_match, text)
    if not cleaned.strip(" \t\n\r-—:："):
        return ""
    return cleaned
