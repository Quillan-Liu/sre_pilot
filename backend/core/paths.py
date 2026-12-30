"""项目路径常量。"""

from pathlib import Path


# 仓库根目录：本文件位于 <root>/backend/core/paths.py，向上两级即项目根。
PROJECT_ROOT = Path(__file__).resolve().parents[2]
