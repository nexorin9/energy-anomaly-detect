"""院内台账层（id 20）：换表倍率 / 楼栋作息 / 往次结论 + 文件投递导入器。

三张台账决定基线怎么分段（meter_change）、工作日夜间与周末节假日怎么分桶
（building_schedule）、往次结论怎么带出（past_conclusion）。表结构与仓储
方法在 ``ledger.py``（Task 4 已落位），本包只补**业务语义**：

* :mod:`~energy_detect.reference.ledger_importer` —— 文件投递 xlsx/csv 台账
  导入器（缺列显式报错 / 编码探测 / 日期格式混用归一 / 楼栋名 strip /
  业务键 upsert 且每次留审计）；
* ``ordered_changes`` / ``buckets`` / ``latest_conclusion`` —— 引擎侧查询
  接口（id 7 换表点分段、id 21 作息分桶基线、id 38 结论回流消费）。
"""

from .ledger_importer import (
    LedgerImportError,
    LedgerImportReport,
    MissingColumnError,
    RejectedLedgerRow,
    buckets,
    import_ledger_file,
    latest_conclusion,
    ordered_changes,
)

__all__ = [
    "LedgerImportError",
    "LedgerImportReport",
    "MissingColumnError",
    "RejectedLedgerRow",
    "buckets",
    "import_ledger_file",
    "latest_conclusion",
    "ordered_changes",
]