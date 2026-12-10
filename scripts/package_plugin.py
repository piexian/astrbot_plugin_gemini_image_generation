"""从插件源码构建可直接安装的 AstrBot 发布包。"""

import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = "astrbot_plugin_gemini_image_generation"
CONTENTS = (
    ".astrbot-plugin",
    "contract",
    "docs",
    "templates",
    "tl",
    "views",
    "CHANGELOG.md",
    "LICENSE",
    "README.md",
    "_conf_schema.json",
    "logo.png",
    "main.py",
    "metadata.yaml",
    "requirements.txt",
    "service_protocol.py",
)


def build(output: Path) -> None:
    """打包运行文件和类型存根，跳过 Python 字节码。"""
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for entry in CONTENTS:
            source = ROOT / entry
            files = sorted(source.rglob("*")) if source.is_dir() else [source]
            for path in files:
                if (
                    path.is_dir()
                    or "__pycache__" in path.parts
                    or path.suffix == ".pyc"
                ):
                    continue
                archive.write(path, f"{PLUGIN}/{path.relative_to(ROOT).as_posix()}")
        archive.getinfo(f"{PLUGIN}/contract/image-generation/__init__.pyi")


if __name__ == "__main__":
    build(Path(sys.argv[1]))
