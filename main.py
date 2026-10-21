#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""兼容入口：python main.py --once

逻辑都在 excelreport 包里；这个文件保持原样，是为了让 run.bat 和原有的
命令习惯继续可用。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from excelreport.engine import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
