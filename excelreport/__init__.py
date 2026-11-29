"""excel-template-report —— 按 Excel 模板自动汇总原始数据并出日报。

引擎把「模板长什么样」和「数据怎么映射」都放在 config.yaml 里，
所以换一个 Excel 模板只需要改配置，不用改代码。

    from excelreport.engine import main
    main(["--once"])            # 等价于 python main.py --once
"""

__version__ = "4.0.0"
__all__ = ["__version__", "main"]


def main(argv=None):
    from .engine import main as _main

    return _main(argv)
